"""The day map: one closed record per Claude Code thread and day, read from local transcripts (#914, #915).

``transcripts`` reads, ``records`` defines and validates the value forms, ``settings`` holds the
user's choices and the only computation of a day, and ``python -m src.daymap`` is the command line.
See docs/day-map.md for what is read, what is kept and what is never kept.
"""
