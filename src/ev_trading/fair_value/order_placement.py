"""Live +EV maker buys on Kalshi and Polymarket.

Odds scoring and Discord/X cards stay on. Flip ENABLED to pause/resume orders.
"""

from __future__ import annotations

# Active. Post-only maker orders expiring at kickoff; still requires --live or POLYMAKER_LIVE=1.
ENABLED = True

PAUSE_DETAIL = "+EV order placement paused"
