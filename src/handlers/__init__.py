"""Lambda entry points: parse the event, call adapters + core, write back.

Handlers contain orchestration only. Any decision about money, ordering,
months, duplicates, or status belongs in ``core``.
"""
