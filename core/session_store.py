"""Atomic, local session persistence. Python objects and QGIS state are never serialized."""
from ..i18n import tr
import json
from pathlib import Path
import sqlite3
from datetime import datetime, timezone
from uuid import uuid4


class SessionStore:
    def __init__(self, path):
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        self.connection = sqlite3.connect(str(path))
        self.connection.execute('CREATE TABLE IF NOT EXISTS sessions (id TEXT PRIMARY KEY, title TEXT NOT NULL, updated TEXT NOT NULL, payload TEXT NOT NULL)')
        self.connection.execute('CREATE INDEX IF NOT EXISTS sessions_updated_idx ON sessions(updated DESC)')
        self.connection.commit()

    def save(self, session_id, title, payload):
        session_id = session_id or str(uuid4())
        serialized = json.dumps(payload, ensure_ascii=False)
        with self.connection:
            self.connection.execute('INSERT OR REPLACE INTO sessions VALUES (?, ?, ?, ?)',
                                    (session_id, title, datetime.now(timezone.utc).isoformat(), serialized))
        return session_id

    def list(self, limit=25, offset=0, search=''):
        if search:
            escaped = search.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')
            return self.connection.execute(
                "SELECT id, title, updated FROM sessions WHERE title LIKE ? ESCAPE '\\' "
                'ORDER BY updated DESC LIMIT ? OFFSET ?', ('%' + escaped + '%', limit, offset)).fetchall()
        return self.connection.execute(
            'SELECT id, title, updated FROM sessions ORDER BY updated DESC LIMIT ? OFFSET ?',
            (limit, offset)).fetchall()

    def latest_id(self):
        row = self.connection.execute('SELECT id FROM sessions ORDER BY updated DESC LIMIT 1').fetchone()
        return row[0] if row else None

    def exists(self, session_id):
        return self.connection.execute('SELECT 1 FROM sessions WHERE id = ?', (session_id,)).fetchone() is not None

    def load(self, session_id):
        row = self.connection.execute('SELECT payload FROM sessions WHERE id = ?', (session_id,)).fetchone()
        if row is None:
            raise ValueError(tr('Session not found'))
        payload = json.loads(row[0])
        if not isinstance(payload, dict) or payload.get('version') != 1:
            raise ValueError(tr('Unsupported session format'))
        if not isinstance(payload.get('history'), list) or not isinstance(payload.get('messages'), list):
            raise ValueError(tr('Could not read session history'))
        if not all(isinstance(payload.get(key, ""), str) for key in ("model", "draft", "title")):
            raise ValueError(tr('Invalid session settings format'))
        for key in ('enable_skills', 'enable_connectors'):
            if not isinstance(payload.get(key, False), bool):
                raise ValueError(tr('Invalid skill or connector settings'))
        if payload.get('provider', 'claude') not in ('claude', 'codex'):
            raise ValueError(tr('Unsupported agent'))
        service = payload.get('model_service', {'endpoint': 'default'})
        if (not isinstance(service, dict) or not isinstance(service.get('endpoint'), str) or
                not isinstance(service.get('api', False), bool)):
            raise ValueError(tr('Invalid session settings format'))
        transcript = payload.get('api_messages', [])
        if not isinstance(transcript, list) or any(
                not isinstance(turn, dict) or turn.get('role') not in ('user', 'assistant') or
                not isinstance(turn.get('text'), str) or
                not all(isinstance(path, str) for path in turn.get('images', [])) for turn in transcript):
            raise ValueError(tr('Invalid session resume state'))
        if not isinstance(payload.get('agent_started', False), bool):
            raise ValueError(tr('Invalid session resume state'))
        if payload.get('native_session_id') is not None and not isinstance(payload['native_session_id'], str):
            raise ValueError(tr('Invalid agent session ID'))
        overrides = payload.get('codex_capabilities', {})
        if (not isinstance(overrides, dict) or set(overrides) - {'skills', 'connectors'} or
                any(not isinstance(rows, dict) or any(not isinstance(key, str) or type(value) is not bool
                    for key, value in rows.items()) for rows in overrides.values())):
            raise ValueError(tr('Invalid Codex skill or connector settings'))
        claude_skills = payload.get('claude_skills', {})
        if (not isinstance(claude_skills, dict) or
                any(not isinstance(name, str) or not name or value not in ('on', 'off')
                    for name, value in claude_skills.items())):
            raise ValueError(tr('Invalid Claude skill settings'))
        claude_connectors = payload.get('claude_connectors', {})
        if (not isinstance(claude_connectors, dict) or
                any(not isinstance(name, str) or not name.strip() or type(enabled) is not bool
                    for name, enabled in claude_connectors.items())):
            raise ValueError(tr('Invalid Claude connector settings'))
        cursor = payload.get('sent_history', 0)
        if type(cursor) is not int or not 0 <= cursor <= len(payload['history']):
            raise ValueError(tr('Invalid session resume position'))
        for message in payload['messages']:
            if not isinstance(message, dict) or not all(isinstance(message.get(key), str) for key in ('role', 'text', 'code')):
                raise ValueError(tr('Invalid saved message format'))
        for entry in payload['history']:
            if not isinstance(entry, dict) or entry.get('role') not in ('user', 'assistant', 'bridge') or 'content' not in entry:
                raise ValueError(tr('Invalid saved history format'))
            if entry['role'] == 'user' and (not isinstance(entry['content'], str) or any(
                    not isinstance(entry.get(key, []), list) or not all(isinstance(path, str) for path in entry.get(key, []))
                    for key in ('attachments', 'attached_images'))):
                raise ValueError(tr('Invalid saved history format'))
        return payload

    def delete(self, session_id):
        with self.connection:
            self.connection.execute('DELETE FROM sessions WHERE id = ?', (session_id,))

    def delete_others(self, session_id):
        """Remove history while preserving the session currently shown in the dock."""
        with self.connection:
            self.connection.execute('DELETE FROM sessions WHERE id != ?', (session_id,))

    def close(self):
        self.connection.close()
