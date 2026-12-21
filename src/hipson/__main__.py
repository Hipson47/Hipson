"""`python -m hipson` - used by agent hooks so they run the same installation that enabled them."""

from hipson.cli import main

raise SystemExit(main())
