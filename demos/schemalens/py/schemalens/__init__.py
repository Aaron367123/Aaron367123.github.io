"""schemalens: reverse-engineer the schema of an unknown database or folder of CSVs.

The core is standard-library only so it also runs under Pyodide in the browser.
"""

__version__ = "0.1.0"

from .analyze import Analysis, AnalysisOptions, analyze  # noqa: E402
from .sources import CSVSource, Source, SQLiteSource, open_source  # noqa: E402

__all__ = [
    "Analysis",
    "AnalysisOptions",
    "CSVSource",
    "SQLiteSource",
    "Source",
    "analyze",
    "open_source",
    "__version__",
]
