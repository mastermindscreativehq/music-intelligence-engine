# Importing the tests package isolates the production database for the whole
# test process (unittest discovery and pytest alike). See tests/_db_safety.py.
from tests._db_safety import isolate_production_database

isolate_production_database()
