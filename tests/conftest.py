"""pytest bootstrap: isolate the production database before collection.

Runs before any test module (and therefore before ``backend.app`` loads
``.env``). See ``tests/_db_safety.py``.
"""
from tests._db_safety import isolate_production_database

isolate_production_database()
