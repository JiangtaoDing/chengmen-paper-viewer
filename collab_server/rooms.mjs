/**
 * Multi-Project Room Registry & Role-Based Access Control (RBAC) for Chengmen Collab Server.
 *
 * Roles:
 *   - owner:     full control (all editor caps + Git Sync + history rollback + locks + room invites)
 *   - editor:    co-edit .tex, compile, create/rename/upload files, async draft & merge, comments
 *   - commenter: read-only source & PDF + review comments (create/reply/resolve/reopen) + Diff PDF review
 *   - viewer:    strictly read-only PDF / Chinese companion / source / comments / history diff
 */

import { randomBytes, timingSafeEqual } from 'node:crypto';
import { existsSync, mkdirSync, readFileSync, renameSync, unlinkSync, writeFileSync } from 'node:fs';
import { basename, dirname, isAbsolute, join, relative, resolve } from 'node:path';

function normPathKey(p) {
  const abs = resolve(String(p || ''));
  return process.platform === 'win32' ? abs.toLowerCase() : abs;
}

export const ROLES = ['viewer', 'commenter', 'editor', 'owner'];
const ROLE_RANK = { viewer: 1, commenter: 2, editor: 3, owner: 4 };

export function roleAtLeast(role, minRole) {
  return (ROLE_RANK[role] || 0) >= (ROLE_RANK[minRole] || 99);
}

export function safeTokenEqual(a, b) {
  if (typeof a !== 'string' || typeof b !== 'string' || !a || !b) return false;
  const ba = Buffer.from(a, 'utf-8');
  const bb = Buffer.from(b, 'utf-8');
  if (ba.length !== bb.length) return false;
  return timingSafeEqual(ba, bb);
}

function makeRoomId(preferred = '') {
  const slug = String(preferred || '')
    .toLowerCase()
    .replace(/\.pdf$/i, '')
    .replace(/[^a-z0-9_-]+/g, '-')
    .replace(/^-+|-+$/g, '')
    .slice(0, 32);
  if (slug && slug.length >= 2) return slug;
  return `room-${randomBytes(4).toString('hex')}`;
}

function makeRoleTokens() {
  return {
    owner: `own_${randomBytes(18).toString('hex')}`,
    editor: `edt_${randomBytes(18).toString('hex')}`,
    commenter: `cmt_${randomBytes(18).toString('hex')}`,
    viewer: `vwr_${randomBytes(18).toString('hex')}`,
  };
}

function isValidRoleTokens(tokens) {
  if (!tokens || typeof tokens !== 'object') return false;
  for (const role of ROLES) {
    if (typeof tokens[role] !== 'string' || !tokens[role].trim()) return false;
  }
  return true;
}

export class RoomRegistry {
  constructor(dataDir) {
    this.dataDir = resolve(dataDir);
    this.storePath = join(this.dataDir, 'collab_rooms.json');
    this.vaultPath = join(this.dataDir, 'room_tokens_vault.json');
    this.rooms = new Map();
    this.tokenVault = new Map(); // normPathKey(pdfPath) -> { roomId, pdfPath, tokens, updatedAt }
    this._load();
  }

  _atomicWriteJson(targetPath, payload) {
    mkdirSync(this.dataDir, { recursive: true });
    const tmp = `${targetPath}.tmp.${process.pid}.${Date.now()}.${randomBytes(4).toString('hex')}`;
    try {
      writeFileSync(tmp, JSON.stringify(payload, null, 2), 'utf-8');
      let lastErr = null;
      for (let attempt = 0; attempt < 6; attempt++) {
        try {
          renameSync(tmp, targetPath);
          lastErr = null;
          break;
        } catch (err) {
          const code = err && err.code;
          if (code === 'EPERM' || code === 'EBUSY' || code === 'EACCES') {
            lastErr = err;
            try {
              Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, 15 * (attempt + 1));
            } catch {}
            continue;
          }
          throw err;
        }
      }
      if (lastErr) throw lastErr;
    } finally {
      try { if (existsSync(tmp)) unlinkSync(tmp); } catch {}
    }
  }

  _load() {
    if (existsSync(this.vaultPath)) {
      try {
        const rawVault = JSON.parse(readFileSync(this.vaultPath, 'utf-8'));
        const entries = Array.isArray(rawVault?.entries) ? rawVault.entries : [];
        for (const e of entries) {
          if (e && e.pdfPath && isValidRoleTokens(e.tokens)) {
            const key = normPathKey(e.pdfPath);
            this.tokenVault.set(key, {
              roomId: String(e.roomId || '').trim(),
              pdfPath: resolve(String(e.pdfPath)),
              tokens: {
                owner: e.tokens.owner.trim(),
                editor: e.tokens.editor.trim(),
                commenter: e.tokens.commenter.trim(),
                viewer: e.tokens.viewer.trim(),
              },
              updatedAt: e.updatedAt || new Date().toISOString(),
            });
          }
        }
      } catch {
        // ignore corrupted vault and rebuild cleanly
      }
    }
    let vaultDirty = false;
    if (existsSync(this.storePath)) {
      try {
        const raw = JSON.parse(readFileSync(this.storePath, 'utf-8'));
        const list = Array.isArray(raw?.rooms) ? raw.rooms : [];
        for (const r of list) {
          if (r && r.roomId && r.pdfPath) {
            this.rooms.set(r.roomId, r);
            const key = normPathKey(r.pdfPath);
            if (!this.tokenVault.has(key) && isValidRoleTokens(r.tokens)) {
              this.tokenVault.set(key, {
                roomId: String(r.roomId),
                pdfPath: resolve(String(r.pdfPath)),
                tokens: {
                  owner: r.tokens.owner.trim(),
                  editor: r.tokens.editor.trim(),
                  commenter: r.tokens.commenter.trim(),
                  viewer: r.tokens.viewer.trim(),
                },
                updatedAt: r.createdAt || new Date().toISOString(),
              });
              vaultDirty = true;
            }
          }
        }
      } catch {
        // ignore corrupted store and start fresh
      }
    }
    if (vaultDirty) {
      try { this._saveVault(); } catch {}
    }
  }

  _save() {
    this._atomicWriteJson(this.storePath, {
      version: 1,
      updatedAt: new Date().toISOString(),
      rooms: Array.from(this.rooms.values()),
    });
  }

  _saveVault() {
    this._atomicWriteJson(this.vaultPath, {
      version: 1,
      updatedAt: new Date().toISOString(),
      entries: Array.from(this.tokenVault.values()),
    });
  }

  _rememberInVault(room) {
    if (!room || !room.pdfPath || !isValidRoleTokens(room.tokens)) return;
    const key = normPathKey(room.pdfPath);
    this.tokenVault.set(key, {
      roomId: room.roomId,
      pdfPath: resolve(room.pdfPath),
      tokens: { ...room.tokens },
      updatedAt: new Date().toISOString(),
    });
    this._saveVault();
  }

  createOrGetRoom({ pdfPath, roomId = '', title = '', rotateTokens = false }) {
    const absPdf = resolve(pdfPath);
    const absKey = normPathKey(absPdf);
    const paperDir = dirname(absPdf);
    if (!roomId) {
      for (const existing of this.rooms.values()) {
        if (normPathKey(existing.pdfPath) === absKey) {
          if (rotateTokens) {
            existing.tokens = makeRoleTokens();
            existing.rotatedAt = new Date().toISOString();
            this._save();
            this._rememberInVault(existing);
          }
          return existing;
        }
      }
    }
    const vaultRec = this.tokenVault.get(absKey) || null;
    const vaultId = (vaultRec && typeof vaultRec.roomId === 'string' && /^[a-z0-9][a-z0-9_-]{1,39}$/.test(vaultRec.roomId))
      ? vaultRec.roomId
      : '';
    let id = roomId ? makeRoomId(roomId) : (vaultId || makeRoomId(basename(absPdf, '.pdf')));
    if (this.rooms.has(id) && normPathKey(this.rooms.get(id).pdfPath) !== absKey) {
      const baseSlug = id.slice(0, 27).replace(/-+$/, '') || 'room';
      id = `${baseSlug}-${randomBytes(2).toString('hex')}`;
    }
    if (this.rooms.has(id)) {
      const existing = this.rooms.get(id);
      if (rotateTokens) {
        existing.tokens = makeRoleTokens();
        existing.rotatedAt = new Date().toISOString();
        this._save();
        this._rememberInVault(existing);
      }
      return existing;
    }
    const tokens = (!rotateTokens && vaultRec && isValidRoleTokens(vaultRec.tokens))
      ? { ...vaultRec.tokens }
      : makeRoleTokens();
    const room = {
      roomId: id,
      title: String(title || basename(absPdf, '.pdf')),
      pdfPath: absPdf,
      paperDir,
      tokens,
      createdAt: new Date().toISOString(),
    };
    this.rooms.set(id, room);
    this._save();
    this._rememberInVault(room);
    return room;
  }

  getRoom(roomId) {
    return this.rooms.get(String(roomId || '').trim()) || null;
  }

  deleteRoom(roomId) {
    const id = String(roomId || '').trim();
    const existing = this.rooms.get(id) || null;
    if (!existing) return null;
    this.rooms.delete(id);
    this._save();
    return existing;
  }

  listRooms() {
    return Array.from(this.rooms.values()).map((r) => ({
      roomId: r.roomId,
      title: r.title,
      pdfName: basename(r.pdfPath),
      createdAt: r.createdAt,
    }));
  }

  authenticate(room, token) {
    if (!room || !room.tokens || typeof token !== 'string' || !token.trim()) return null;
    const tok = token.trim();
    for (const role of ['owner', 'editor', 'commenter', 'viewer']) {
      if (safeTokenEqual(room.tokens[role], tok)) {
        return role;
      }
    }
    return null;
  }

  buildInviteLinks(room, baseOrigin, requesterRole) {
    const origin = String(baseOrigin || '').replace(/\/+$/, '');
    const links = {};
    if (roleAtLeast(requesterRole, 'owner')) {
      links.owner = `${origin}/r/${encodeURIComponent(room.roomId)}?token=${room.tokens.owner}`;
      links.editor = `${origin}/r/${encodeURIComponent(room.roomId)}?token=${room.tokens.editor}`;
      links.commenter = `${origin}/r/${encodeURIComponent(room.roomId)}?token=${room.tokens.commenter}`;
      links.viewer = `${origin}/r/${encodeURIComponent(room.roomId)}?token=${room.tokens.viewer}`;
    } else if (roleAtLeast(requesterRole, 'editor')) {
      links.editor = `${origin}/r/${encodeURIComponent(room.roomId)}?token=${room.tokens.editor}`;
      links.commenter = `${origin}/r/${encodeURIComponent(room.roomId)}?token=${room.tokens.commenter}`;
      links.viewer = `${origin}/r/${encodeURIComponent(room.roomId)}?token=${room.tokens.viewer}`;
    } else if (roleAtLeast(requesterRole, 'commenter')) {
      links.commenter = `${origin}/r/${encodeURIComponent(room.roomId)}?token=${room.tokens.commenter}`;
      links.viewer = `${origin}/r/${encodeURIComponent(room.roomId)}?token=${room.tokens.viewer}`;
    } else {
      links.viewer = `${origin}/r/${encodeURIComponent(room.roomId)}?token=${room.tokens.viewer}`;
    }
    return links;
  }
}

/**
 * Authorize an MCP tool call for a given room + role and strictly scope all path
 * arguments inside `room.paperDir` / `room.pdfPath` so remote users cannot escape
 * to other files on the host machine.
 */
export function authorizeAndScopeToolCall(room, role, toolName, rawArgs = {}) {
  const args = rawArgs && typeof rawArgs === 'object' ? { ...rawArgs } : {};
  const action = String(args.action || '').trim();

  const minRoleByTool = {
    open_paper: 'viewer',
    list_paper_locks: 'viewer',
    app_get_meta: 'viewer',
    app_get_zh: 'viewer',
    app_get_page_svg: 'viewer',
    app_get_page_png: 'viewer',
    app_get_text_layer: 'viewer',
    app_get_tex: 'viewer',
    app_list_files: 'viewer',
    app_synctex: 'viewer',
    app_get_diff_page_svg: 'viewer',
    app_get_venue_refs: 'viewer',
    app_get_state: 'viewer',
    app_save_state: 'viewer',

    app_build_diff_pdf: 'editor',

    app_save_tex: 'editor',
    app_compile_tex: 'editor',
    sync_paper_companion: 'editor',
    app_save_venue_refs: 'editor',
    app_search_venue_refs: 'editor',
    app_download_venue_ref: 'editor',

    app_update_locks: 'owner',
    app_git_sync: 'owner',
    app_select_paper: 'owner',
  };

  let requiredRole = minRoleByTool[toolName];
  if (toolName === 'app_manage_file') {
    requiredRole = action === 'preview_asset' ? 'viewer' : 'editor';
  } else if (toolName === 'app_comments') {
    if (!action || action === 'list' || action === 'export_markdown') requiredRole = 'viewer';
    else if (['create_thread', 'reply', 'resolve', 'reopen', 'reanchor_thread'].includes(action)) requiredRole = 'commenter';
    else if (action === 'delete_thread') requiredRole = 'editor';
    else requiredRole = 'owner';
  } else if (toolName === 'app_git_history') {
    if (!action || ['timeline', 'show_commit', 'file_at_rev', 'compare_revs'].includes(action)) requiredRole = 'viewer';
    else if (action === 'restore_file') requiredRole = 'owner';
    else requiredRole = 'owner';
  } else if (toolName === 'app_edits') {
    if (!action || action === 'get' || action === 'git_blame') requiredRole = 'viewer';
    else if (action === 'clear') requiredRole = 'editor';
    else requiredRole = 'owner';
  }

  if (!requiredRole) {
    return { ok: false, status: 403, error: `Tool '${toolName}' is not exposed over collaborative RPC` };
  }
  if (!roleAtLeast(role, requiredRole)) {
    return {
      ok: false,
      status: 403,
      error: `权限不足：当前角色 '${role}' 无法执行 '${toolName}'（需要 '${requiredRole}' 或更高权限）`,
    };
  }

  const isInsidePaperDir = (p) => {
    const abs = resolve(p);
    const rel = relative(room.paperDir, abs);
    return rel === '' || (!rel.startsWith('..') && !isAbsolute(rel));
  };

  if (toolName === 'open_paper') {
    args.pdf_path = room.pdfPath;
    delete args.paper_dir;
    delete args.file;
    delete args.zh_path;
    delete args.open_browser;
  } else if (toolName === 'app_select_paper') {
    // Rooms are pinned to a single manuscript PDF; reject switching to an unrelated PDF
    // so subsequent room-scoped RPCs never mix metadata of another file with room.pdfPath.
    const candidate = args.pdf_path || (args.file ? join(room.paperDir, String(args.file)) : room.pdfPath);
    if (!isInsidePaperDir(candidate)) {
      return { ok: false, status: 403, error: 'Refused: target PDF escapes room directory' };
    }
    if (normPathKey(candidate) !== normPathKey(room.pdfPath)) {
      return { ok: false, status: 403, error: '当前协同房间仅绑定单篇主稿 PDF，请勿在房间内切换其他 PDF' };
    }
    args.pdf_path = room.pdfPath;
    delete args.paper_dir;
    delete args.file;
    delete args.zh_path;
  } else if (toolName === 'app_get_state' || toolName === 'app_save_state') {
    // Handled locally by collab server without exposing host global state
  } else {
    args.pdf_path = room.pdfPath;
    delete args.paper_dir;
    delete args.file;
    delete args.zh_path;
    if (
      toolName === 'app_get_venue_refs'
      || toolName === 'app_save_venue_refs'
      || toolName === 'app_search_venue_refs'
      || toolName === 'app_download_venue_ref'
    ) {
      args._restrict_to_paper_dir = true;
    }
  }

  return { ok: true, scopedArgs: args };
}
