import os

# Tests never download the S&P 500 membership history; the point-in-time path is tested with
# monkeypatched data (test_research.py::test_point_in_time_universe).
os.environ.setdefault("SWINGRANK_RESEARCH_UNIVERSE", "all")
