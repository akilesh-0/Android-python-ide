"""Built-in Elyx editor themes.

Keep the visual palettes in this module so future custom-theme support can
extend the theme registry without making ide_main.py larger.
"""

DEFAULT_THEME = "Elyx Dark"

THEMES = {
    "Elyx Dark": {
        "description": "Elyx's signature black and violet theme",
        "pygments": "dracula",
        "colors": {
            "bg": "#101014", "bar": "#17171F", "panel": "#111118",
            "gutter": "#191923", "border": "#343443", "text": "#F4F2FA",
            "muted": "#88839B", "accent": "#A855F7", "output": "#E4E1EC",
            "button": "#292536", "run": "#287A53", "stop": "#B83D52",
            "primary": "#7040B8", "status": "#262039",
            "selection": "#A855F755", "search": "#F5C45145",
            "search_current": "#FF9E465F",
        },
    },
    "Elyx Light": {
        "description": "A clean light workspace with violet accents",
        "pygments": "friendly",
        "colors": {
            "bg": "#F5F5F8", "bar": "#E7E7ED", "panel": "#FFFFFF",
            "gutter": "#ECECF2", "border": "#D0CFDA", "text": "#252432",
            "muted": "#777487", "accent": "#7041C6", "output": "#292735",
            "button": "#DCD9E8", "run": "#278451", "stop": "#C43D50",
            "primary": "#7041C6", "status": "#E1DCEE",
            "selection": "#9870E755", "search": "#F2C94C55",
            "search_current": "#F2994A75",
        },
    },
    "Catppuccin": {
        "description": "Soft pastel colours on a dark base",
        "pygments": "one-dark",
        "colors": {
            "bg": "#1E1E2E", "bar": "#181825", "panel": "#181825",
            "gutter": "#232336", "border": "#45475A", "text": "#CDD6F4",
            "muted": "#9399B2", "accent": "#CBA6F7", "output": "#CDD6F4",
            "button": "#313244", "run": "#40A77A", "stop": "#E66B82",
            "primary": "#89B4FA", "status": "#24243A",
            "selection": "#CBA6F755", "search": "#F9E2AF45",
            "search_current": "#FAB38766",
        },
    },
    "Dracula": {
        "description": "A vivid dark theme with purple highlights",
        "pygments": "dracula",
        "colors": {
            "bg": "#282A36", "bar": "#21222C", "panel": "#1B1C25",
            "gutter": "#242530", "border": "#3A3D4D", "text": "#F8F8F2",
            "muted": "#6C7293", "accent": "#BD93F9", "output": "#E6E6E6",
            "button": "#343746", "run": "#2E8B57", "stop": "#C0392B",
            "primary": "#0E639C", "status": "#0E639C",
            "selection": "#BD93F955", "search": "#F1FA8C44",
            "search_current": "#FFB86C66",
        },
    },
    "Solarized": {
        "description": "Balanced blue-green tones with warm accents",
        "pygments": "solarized-dark",
        "colors": {
            "bg": "#002B36", "bar": "#073642", "panel": "#00252E",
            "gutter": "#073642", "border": "#24545D", "text": "#EEE8D5",
            "muted": "#839496", "accent": "#2AA198", "output": "#EEE8D5",
            "button": "#164B56", "run": "#498B65", "stop": "#CB4B16",
            "primary": "#268BD2", "status": "#073642",
            "selection": "#2AA19855", "search": "#B5890044",
            "search_current": "#CB4B1666",
        },
    },
    "Monokai": {
        "description": "High-contrast colours for a lively editor",
        "pygments": "monokai",
        "colors": {
            "bg": "#272822", "bar": "#1E1F1A", "panel": "#20211C",
            "gutter": "#22231D", "border": "#494A40", "text": "#F8F8F2",
            "muted": "#A6A692", "accent": "#A6E22E", "output": "#F8F8F2",
            "button": "#3A3B32", "run": "#4C8C45", "stop": "#F92672",
            "primary": "#66D9EF", "status": "#3B3C32",
            "selection": "#A6E22E44", "search": "#E6DB7444",
            "search_current": "#FD971F66",
        },
    },
}


def get_theme(name):
    """Return the named theme, falling back safely to the default."""
    return THEMES.get(name, THEMES[DEFAULT_THEME])
