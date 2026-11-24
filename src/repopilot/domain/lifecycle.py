from __future__ import annotations

from typing import Literal

RunStatus = Literal[
    'queued', 'running', 'completed', 'failed', 'blocked', 'exhausted', 'cancelled', 'interrupted',
]
DeliveryState = Literal['delivering', 'failed', 'completed']
