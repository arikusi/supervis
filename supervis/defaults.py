"""Provider defaults, in one place.

Their own module because config, session and commands all need them, and any
two of those importing each other would be a cycle.
"""

DEFAULT_BASE_URL = "https://api.deepseek.com"
DEFAULT_MODEL = "deepseek-flash"  # DeepSeek V4.1 Flash
DEFAULT_PRO_MODEL = "deepseek-v4-pro"

# What the worker is allowed to do without anyone watching. `auto` lets Claude
# Code's own classifier review each action, which is the mode it is designed to
# run unattended in.
DEFAULT_PERMISSION_MODE = "auto"
