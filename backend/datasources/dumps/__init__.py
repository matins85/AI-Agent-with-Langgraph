"""Restoring uploaded database dumps into isolated databases.

    detect.py    - what kind of dump a file is (from its contents)
    streams.py   - reading through compression layers, safe unpacking, progress
    targets.py   - creating / dropping the isolated database and its restricted user
    restore_*.py - one restorer per database engine
    runner.py    - the whole job: detect -> unpack -> restore -> data source
"""
