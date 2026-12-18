// Metadata-only bridge from local DSH session transcripts to AgentCost Lens.
//
// DSH v4 session logs are concatenated zstd frames. Node 22.15+/24 exposes
// zstdDecompressSync; this script walks the frames, reads assistant/message
// usage and emits ONLY measured token/usage metadata. Prompts, responses,
// reasoning text, tool definitions and tool content never leave this process.
//
// Usage: node scripts/dsh_usage_bridge.mjs [--session ID] [--dsh-home PATH] [--out FILE]

import fs from 'node:fs';
import path from 'node:path';
import os from 'node:os';
import zlib from 'node:zlib';
import crypto from 'node:crypto';

function parseArgs(argv) {
  const result = {};
  for (let i = 0; i < argv.length; i += 1) {
    const key = argv[i];
    if (!key.startsWith('--')) continue;
    result[key.slice(2)] = argv[i + 1];
    i += 1;
  }
  return result;
}

function frameEnd(buffer, start) {
  if (buffer.readUInt32LE(start) !== 0xfd2fb528) throw new Error('bad zstd magic');
  let p = start + 4;
  const descriptor = buffer[p++];
  const contentSizeFlag = descriptor >> 6;
  const singleSegment = (descriptor >> 5) & 1;
  const checksum = (descriptor >> 2) & 1;
  const dictionaryFlag = descriptor & 3;
  if (!singleSegment) p += 1;
  p += [0, 1, 2, 4][dictionaryFlag];
  p += contentSizeFlag === 0 ? (singleSegment ? 1 : 0) : contentSizeFlag === 1 ? 2 : contentSizeFlag === 2 ? 4 : 8;
  while (true) {
    if (p + 3 > buffer.length) throw new Error('truncated zstd block header');
    const blockHeader = buffer[p] | (buffer[p + 1] << 8) | (buffer[p + 2] << 16);
    p += 3;
    const last = blockHeader & 1;
    const blockType = (blockHeader >> 1) & 3;
    const blockSize = blockHeader >> 3;
    if (blockType === 0 || blockType === 2) p += blockSize;
    else if (blockType === 1) p += 1;
    else throw new Error('reserved zstd block');
    if (p > buffer.length) throw new Error('truncated zstd block');
    if (last) break;
  }
  if (checksum) p += 4;
  return p;
}

function decompressSession(file) {
  const buffer = fs.readFileSync(file);
  const chunks = [];
  let offset = 0;
  while (offset < buffer.length) {
    let end;
    try { end = frameEnd(buffer, offset); } catch { break; }
    if (end > buffer.length) break;
    try { chunks.push(zlib.zstdDecompressSync(buffer.subarray(offset, end))); } catch { break; }
    offset = end;
  }
  return Buffer.concat(chunks).toString('utf8');
}

const args = parseArgs(process.argv.slice(2));
if (typeof zlib.zstdDecompressSync !== 'function') {
  console.error('Node 22.15+/24 with zstd support is required');
  process.exit(2);
}
const dshHome = args['dsh-home'] || process.env.DSH_HOME || path.join(os.homedir(), '.dsh');
const wantedSession = args.session || null;
const sessionsRoot = path.join(dshHome, 'sessions');
const records = [];
const toolSets = new Map();
const sessionTitles = new Map();
let files = 0;
let usedFiles = 0;

if (fs.existsSync(sessionsRoot)) {
  for (const workspaceDir of fs.readdirSync(sessionsRoot)) {
    const workspacePath = path.join(sessionsRoot, workspaceDir);
    let workspaceStat;
    try { workspaceStat = fs.statSync(workspacePath); } catch { continue; }
    if (!workspaceStat.isDirectory()) continue;
    for (const sessionDir of fs.readdirSync(workspacePath)) {
      if (wantedSession && sessionDir !== wantedSession) continue;
      const file = path.join(workspacePath, sessionDir, 'session.v4.jsonl.zstd');
      if (!fs.existsSync(file)) continue;
      files += 1;
      let text;
      try { text = decompressSession(file); } catch { continue; }
      let session = null;
      let route = null;
      let currentToolSetId = null;
      let used = false;
      let sessionTitle = null;
      for (const line of text.split('\n')) {
        if (!line.trim()) continue;
        let event;
        try { event = JSON.parse(line); } catch { continue; }
        if (event.type === 'session') { session = event; continue; }
        if (!event.data || typeof event.data !== 'object') continue;
        if (event.type === 'session/title') {
          const title = event.data.title;
          if (typeof title === 'string' && title.trim()) sessionTitle = title.trim();
          continue;
        }
        if (event.type === 'request/header') {
          const config = event.data.header && event.data.header.config;
          if (config && config.provider) route = { provider: config.provider, model: config.model || '' };
          const tools = event.data.header && event.data.header.tools;
          if (Array.isArray(tools)) {
            const signature = JSON.stringify(tools);
            const hash = crypto.createHash('sha1').update(signature).digest('hex').slice(0, 16);
            if (!toolSets.has(hash)) toolSets.set(hash, tools);
            currentToolSetId = hash;
          } else {
            currentToolSetId = null;
          }
        } else if (event.type === 'request/context') {
          if (event.data.provider) route = { provider: event.data.provider, model: event.data.model || '' };
        } else if (event.type === 'assistant/message') {
          const usage = event.data.usage;
          if (!usage || typeof usage !== 'object') continue;
          const source = (event.data.message && event.data.message.source) || {};
          const provider = (route && route.provider) || source.provider || 'unknown';
          const model = (route && route.model) || source.model || 'unknown';
          const sessionId = (session && session.id) || sessionDir;
          const parentSessionId = (session && (session.parentSession || session.parentSessionId)) || null;
          const sessionOrigin = (session && session.origin) || null;
          const delegationDepth = Number((session && session.delegationDepth) || 0);
          const at = Number(event.time || 0);
          if (!Number.isFinite(at) || at <= 0) continue;
          const content = event.data.message && event.data.message.content;
          const calledTools = Array.isArray(content)
            ? content
                .filter((block) => block && block.type === 'tool-call' && block.name)
                .map((block) => ({ id: block.id || null, name: String(block.name) }))
            : [];
          records.push({
            request_id: `dsh:${sessionId}:${event.seq}`,
            seq: event.seq,
            session_id: sessionId,
            task_id: sessionId,
            timestamp: new Date(at).toISOString(),
            time_ms: at,
            provider,
            model,
            tool_set_id: currentToolSetId,
            called_tools: calledTools,
            parent_session_id: parentSessionId,
            session_origin: sessionOrigin,
            delegation_depth: Number.isFinite(delegationDepth) ? delegationDepth : 0,
            usage: {
              inputTokens: Number(usage.inputTokens || 0),
              outputTokens: Number(usage.outputTokens || 0),
              cacheReadTokens: Number(usage.cacheReadTokens || 0),
              cacheWriteTokens: Number(usage.cacheWriteTokens || 0),
              reasoningTokens: Number(usage.reasoningTokens || 0),
            },
          });
          used = true;
        }
      }
      const finalSessionId = (session && session.id) || sessionDir;
      if (sessionTitle && finalSessionId) sessionTitles.set(finalSessionId, sessionTitle);
      if (used) usedFiles += 1;
    }
  }
}

const payload = JSON.stringify({
  version: 2,
  records,
  tool_sets: Object.fromEntries(toolSets),
  session_titles: Object.fromEntries(sessionTitles),
});
if (args.out) fs.writeFileSync(args.out, payload, 'utf8');
else process.stdout.write(payload);
console.error(JSON.stringify({ files, usedFiles, records: records.length, toolSets: toolSets.size }));
