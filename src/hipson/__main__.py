"""`python -m hipson` - used by agent hooks so they run the same installation that enabled them."""

import sys

if sys.argv[1:2] == ["hook"]:  # runs every time an agent stops: do not load the rest of the CLI for it
    from hipson.checks.cli import hook_main as main
else:
    from hipson.cli import main

raise SystemExit(main())
