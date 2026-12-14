/**
 * WAACT serverless WhatsApp sync (Vercel Node function).
 *
 * Triggered ~every minute by an external pinger (cron-job.org) or Vercel Cron:
 *   GET /api/sync?secret=CRON_SECRET
 *
 * Each cycle:
 *   1. Acquire a distributed lock (waact_locks, TTL) — one session at a time.
 *   2. Restore the WhatsApp session from Postgres (waact_connector_state.session_blob).
 *   3. Launch @sparticuz/chromium + whatsapp-web.js.
 *   4. Forward inbound messages to the FastAPI webhook, send the returned reply.
 *   5. Drain the outbound queue (waact_outbound_queue).
 *   6. Persist the session back to Postgres, update state (QR / connected / errors).
 *
 * Environment:
 *   DATABASE_URL              Supabase pooler connection string (required)
 *   WHATSAPP_WEBHOOK_SECRET   webhook shared secret (required in production)
 *   CRON_SECRET               protects this endpoint (required in production)
 *   BACKEND_URL               optional; defaults to https://$VERCEL_URL
 */

const { Client, LocalAuth } = require('whatsapp-web.js');
const chromium = require('@sparticuz/chromium');
const puppeteer = require('puppeteer');
const AdmZip = require('adm-zip');
const QRCode = require('qrcode');
const { Client: PgClient } = require('pg');

export const maxDuration = 120;

const SESSION_DIR = '/tmp/.wwebjs_auth';
const LOCK_NAME = 'wa_sync';
const LOCK_TTL_SECONDS = 240;
const INSTANCE_ID = `${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;

function json(res, status, body) {
  res.statusCode = status;
  res.setHeader('content-type', 'application/json; charset=utf-8');
  res.end(JSON.stringify(body));
}

function requireEnv(name) {
  const value = process.env[name];
  if (!value) throw new Error(`Missing env: ${name}`);
  return value;
}

function backendBaseUrl() {
  const explicit = process.env.BACKEND_URL;
  if (explicit) return explicit.replace(/\/+$/, '');
  if (process.env.VERCEL_URL) return `https://${process.env.VERCEL_URL}`;
  return 'http://localhost:8000';
}

function dbConfig() {
  const connectionString = requireEnv('DATABASE_URL');
  const isLocal = /localhost|127\.0\.0\.1/.test(connectionString);
  return {
    connectionString,
    ssl: isLocal ? undefined : { rejectUnauthorized: false },
    connectionTimeoutMillis: 15000,
  };
}

// ---------------- DB helpers (raw SQL, no ORM) ----------------

async function acquireLock(client) {
  const { rows } = await client.query(
    `INSERT INTO waact_locks (name, locked_by, locked_at)
     VALUES ($1, $2, now())
     ON CONFLICT (name) DO UPDATE
       SET locked_by = $2, locked_at = now()
     WHERE waact_locks.locked_at < now() - ($3 || ' seconds')::interval
     RETURNING name`,
    [LOCK_NAME, INSTANCE_ID, String(LOCK_TTL_SECONDS)]
  );
  return rows.length > 0;
}

async function releaseLock(client) {
  await client.query('DELETE FROM waact_locks WHERE name = $1 AND locked_by = $2', [
    LOCK_NAME,
    INSTANCE_ID,
  ]);
}

async function loadState(client) {
  const { rows } = await client.query(
    'SELECT connected, qr, session_blob, last_ready_at FROM waact_connector_state WHERE id = 1'
  );
  if (rows.length) return rows[0];
  await client.query(
    `INSERT INTO waact_connector_state (id, connected, qr) VALUES (1, false, NULL)
     ON CONFLICT (id) DO NOTHING`
  );
  return { connected: false, qr: null, session_blob: null, last_ready_at: null };
}

async function saveSessionBlob(client, buffer) {
  await client.query(
    `UPDATE waact_connector_state
     SET session_blob = $1, session_updated_at = now(), last_sync_at = now()
     WHERE id = 1`,
    [buffer]
  );
}

async function setState(client, fields) {
  const keys = Object.keys(fields);
  if (!keys.length) return;
  const sets = keys.map((k, i) => `${k} = $${i + 1}`).join(', ');
  await client.query(`UPDATE waact_connector_state SET ${sets} WHERE id = 1`, [
    ...keys.map((k) => fields[k]),
  ]);
}

async function pendingOutbound(client, limit = 15) {
  const { rows } = await client.query(
    `SELECT id, phone, chat_id, message FROM waact_outbound_queue
     WHERE status = 'pending'
     ORDER BY created_at ASC
     LIMIT $1`,
    [limit]
  );
  return rows;
}

async function markOutbound(client, id, ok, error) {
  if (ok) {
    await client.query(
      `UPDATE waact_outbound_queue
       SET status = 'sent', sent_at = now(), error = NULL
       WHERE id = $1`,
      [id]
    );
  } else {
    await client.query(
      `UPDATE waact_outbound_queue
       SET attempts = attempts + 1, error = $2,
           status = CASE WHEN attempts + 1 >= 3 THEN 'failed' ELSE 'pending' END
       WHERE id = $1`,
      [id, String(error || '').slice(0, 500)]
    );
  }
}

// ---------------- WhatsApp helpers ----------------

function phoneFromChatId(chatId) {
  const raw = String(chatId || '');
  if (raw.endsWith('@c.us')) return raw.slice(0, -5);
  if (raw.endsWith('@lid')) return raw; // LID contacts: keep identifier as-is
  return raw;
}

function humanizedDelay(base = 1200) {
  return base + Math.floor(Math.random() * 800);
}

async function forwardInboundAndReply(client, msg, webhookSecret) {
  if (msg.from === 'status@broadcast' || msg.fromMe) return;

  const phone = phoneFromChatId(msg.from);
  let messageText = '';
  let mediaType = null;
  try {
    if (msg.hasMedia) {
      mediaType = msg.type === 'image' ? 'image' : msg.type === 'video' ? 'video'
        : msg.type === 'audio' || msg.type === 'ptt' ? 'audio' : 'document';
    }
    messageText = (msg.body || (mediaType ? `[${mediaType}]` : '')).trim();
  } catch {
    messageText = msg.body || '';
  }
  if (!messageText) return;

  const base = backendBaseUrl();
  let reply = null;
  try {
    const response = await fetch(`${base}/api/whatsapp/webhook`, {
      method: 'POST',
      headers: {
        'content-type': 'application/json',
        'X-Webhook-Secret': webhookSecret,
      },
      body: JSON.stringify({
        phone,
        message: messageText,
        message_id: msg.id && msg.id._serialized ? msg.id._serialized : null,
        media_type: mediaType || 'text',
      }),
    });
    if (response.ok) {
      const data = await response.json();
      reply = data && data.reply ? String(data.reply) : null;
    } else {
      console.error(`[SYNC] webhook ${response.status}`);
    }
  } catch (err) {
    console.error('[SYNC] webhook failed:', err.message);
  }

  if (reply) {
    try {
      await client.sendMessage(msg.from, reply);
    } catch (err) {
      console.error('[SYNC] reply send failed:', err.message);
    }
  }
}

async function drainOutbound(client, pg) {
  const rows = await pendingOutbound(pg);
  let sent = 0;
  for (const row of rows) {
    const chatId = row.chat_id || `${row.phone}@c.us`;
    try {
      await client.sendMessage(chatId, row.message);
      await markOutbound(pg, row.id, true);
      sent += 1;
    } catch (err) {
      await markOutbound(pg, row.id, false, err.message);
    }
    await new Promise((r) => setTimeout(r, humanizedDelay()));
  }
  return sent;
}

async function zipSession() {
  const zip = new AdmZip();
  zip.addLocalFolder(SESSION_DIR, '.wwebjs_auth');
  return zip.toBuffer();
}

async function restoreSession(blob) {
  const fs = require('fs');
  fs.rmSync('/tmp/.wwebjs_auth', { recursive: true, force: true });
  fs.mkdirSync(SESSION_DIR, { recursive: true });
  if (!blob) return;
  const zip = new AdmZip(blob);
  zip.extractAllTo('/tmp', true);
}

// ---------------- Main handler ----------------

export default async function handler(req, res) {
  // Optional warm-up ping without a WhatsApp session (used by uptime monitors).
  const url = new URL(req.url, 'http://localhost');
  const secret = url.searchParams.get('secret') || (req.headers.authorization || '').replace('Bearer ', '');

  const cronSecret = process.env.CRON_SECRET;
  if (cronSecret && secret !== cronSecret) {
    return json(res, 401, { error: 'Unauthorized' });
  }

  const dryRun = url.searchParams.get('dry') === '1';
  if (dryRun) {
    return json(res, 200, { ok: true, mode: 'dry', backend: backendBaseUrl() });
  }

  let webhookSecret;
  let pg;
  let waClient = null;
  try {
    webhookSecret = requireEnv('WHATSAPP_WEBHOOK_SECRET');
  } catch (e) {
    return json(res, 500, { error: e.message });
  }

  try {
    pg = new PgClient(dbConfig());
    await pg.connect();
  } catch (e) {
    return json(res, 500, { error: `DB connect failed: ${e.message}` });
  }

  const summary = { lock: false, restored: false, ready: false, inbound: 0, outbound: 0, qr: false, error: null };

  try {
    summary.lock = await acquireLock(pg);
    if (!summary.lock) {
      await pg.end().catch(() => {});
      return json(res, 200, { ok: true, skipped: 'another sync holds the lock' });
    }

    const state = await loadState(pg);
    await restoreSession(state.session_blob);
    summary.restored = Boolean(state.session_blob);

    const executablePath = await chromium.executablePath();
    waClient = new Client({
      authStrategy: new LocalAuth({ dataPath: SESSION_DIR }),
      puppeteer: {
        executablePath,
        args: chromium.args,
        headless: true,
      },
    });

    waClient.on('qr', async (qr) => {
      try {
        const dataUrl = await QRCode.toDataURL(qr, { margin: 1, width: 320 });
        await setState(pg, { qr: dataUrl, connected: false, last_error: 'waiting_for_qr_scan' });
        summary.qr = true;
      } catch (e) {
        console.error('[SYNC] qr capture failed:', e.message);
      }
    });

    waClient.on('ready', async () => {
      summary.ready = true;
      await setState(pg, { connected: true, qr: null, last_ready_at: new Date().toISOString(), last_error: null });
    });

    waClient.on('message', (msg) => {
      summary.inbound += 1;
      forwardInboundAndReply(waClient, msg, webhookSecret)
        .catch((e) => console.error('[SYNC] inbound failed:', e.message));
    });

    waClient.on('auth_failure', async (m) => {
      await setState(pg, { connected: false, last_error: `auth_failure: ${String(m).slice(0, 200)}` }).catch(() => {});
    });

    waClient.on('disconnected', async (reason) => {
      await setState(pg, { connected: false, last_error: `disconnected: ${String(reason).slice(0, 200)}` }).catch(() => {});
    });

    await waClient.initialize();

    if (summary.ready) {
      // Let the AI pipeline answer any inbound that arrived during init.
      await new Promise((r) => setTimeout(r, 9000));
      summary.outbound = await drainOutbound(waClient, pg);
      // Second drain: replies generated by the first batch.
      await new Promise((r) => setTimeout(r, 5000));
      summary.outbound += await drainOutbound(waClient, pg);
    }

    try {
      const blob = await zipSession();
      await saveSessionBlob(pg, blob);
    } catch (e) {
      console.error('[SYNC] session save failed:', e.message);
    }
  } catch (err) {
    summary.error = String(err.message || err).slice(0, 300);
    try {
      await setState(pg, { last_error: summary.error, last_sync_at: new Date().toISOString() });
    } catch {}
  } finally {
    try {
      if (waClient) await waClient.destroy();
    } catch {}
    try {
      await releaseLock(pg);
    } catch {}
    try {
      await pg.end();
    } catch {}
  }

  return json(res, 200, { ok: !summary.error, ...summary });
}
