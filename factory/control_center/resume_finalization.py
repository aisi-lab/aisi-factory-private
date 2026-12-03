"""Explicit, conversation-scoped finalization of already completed research."""
import json
import re
from pathlib import Path


def resolve(store, root, conversation_id, job_id, _seen=()):
    if job_id in _seen or len(_seen) >= 8:
        raise ValueError("Invalid or excessive resume chain")
    _seen = (*_seen, job_id)
    if not isinstance(job_id, str) or not re.fullmatch(r"director-msg-[0-9a-f]{12,32}", job_id):
        raise ValueError("Invalid saved job identifier")
    with store.db.connect() as db:
        row = db.execute("SELECT text FROM chat_messages WHERE message_id=? AND conversation_id=? AND role='user'",
                         (job_id.removeprefix('director-'), conversation_id)).fetchone()
    if row is None: raise ValueError("Saved job does not belong to this conversation")
    folder = Path(root) / 'artifacts' / job_id
    if folder.resolve().parent != (Path(root)/'artifacts').resolve():
        raise ValueError("Saved job path is outside artifacts")
    if not (folder/'failure.json').is_file() or (folder/'result.md').exists():
        raise ValueError("Only an interrupted job without a published result can be resumed")
    owner = json.loads((folder/'owner.json').read_text())
    if owner.get('text') != row['text']:
        parent = owner.get('resumed_from')
        if not parent or resolve(store, root, conversation_id, parent, _seen) != owner.get('text'):
            raise ValueError("Saved task text does not match the original owner message")
    plan = json.loads((folder/'plan.json').read_text())
    steps = plan.get('steps', [])
    if not steps or any(not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', s.get('id', '')) for s in steps):
        raise ValueError("Invalid saved plan")
    for step in steps:
        answer = json.loads((folder/('completed-' + step['id'] + '.json')).read_text())
        if not isinstance(answer.get('result'), str) or not answer['result'].strip():
            raise ValueError("Research is incomplete; finalization would repeat work")
    return owner['text']
