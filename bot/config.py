import re

import discord

# Set up only the intents this bot actually uses
intents = discord.Intents(
    guilds=True,
    members=True,          # Must be enabled in Dev Portal (Server Members Intent)
    guild_messages=True,
    message_content=True,  # Must be enabled in Dev Portal
)

# ==========================================
# CONSTANTS & CONFIG (Single Source of Truth)
# ==========================================
BLUR_ROLE_ID = 1573815516982935692

# Role ID whose fixed links are always censored and unspoilered media is intercepted
PROBLEM_CHILD_ROLE_ID = 1588050153317736539

# Role ID required to run /prune
PRUNE_ROLE_ID = 1525930444963451081

# Role ID for Boy Lover ("Yaoi & Boys")
BOY_LOVER_ROLE_ID = 1575135768316477472

# Emojis that mark a post as Boy Lover
BOY_EMOJIS = {"♂️"}  # :male_sign:

# Server ID where live-embedded archived tweets are automatically pruned from KV
ARCHIVE_PRUNE_GUILD_ID = 1518715375141781625

# Format: (Label, Role ID) OR (Label, Role ID, Emoji)
ROLE_CATEGORIES = {
    "games": {
        "title": "🎮 Games",
        "placeholder": "Choose what games you're interested in...",
        "roles": [
            ("Blue Archive", "1572323433960702153"),
            ("Fate Series", "1557308005735727164"),
            ("Pokemon", "1558776797141925978"),
            ("Genshin Impact", "1576805475000000676"),
            ("Touhou", "1584544347947270285"),
            ("Umamusume", "1575135905134682143"),
            ("Zenless Zone Zero", "1532406509810487439"),
        ],
    },
    "kinks": {
        "title": "🎀 Kinks",
        "placeholder": "Choose your interests...",
        "roles": [
            ("Armpits", "1576483358278688919", "🕳️"),
            ("Blowjob", "1576483438100353109", "🌬️"),
            ("Dark Skin", "1584546417618194462", "🤎"),
            ("Fat & Chubby", "1576804498687402025", "🐷"),
            ("Feet & Shoes", "1576446897265188944", "🦶"),
            ("Furry", "1573814780089733234", "🐾"),
            ("Futanari", "1566145637270167632", "🍆"),
            ("Genderswap", "1584545784538599515", "🔀"),
            ("Glasses", "1575291858102394950", "👓"),
            ("Guro & Ryona", "1573815516982935692", "🩸"),
            ("Handjob", "1576805392477069322", "✊"),
            ("Incest", "1584543172237983744", "🧬"),
            ("Lolicon or Shotacon", "1569713677215469662", "🍭"),
            ("Mature & Old", "1576804735120445560", "🧓"),
            ("Muscular & Athletic", "1576483708783829023", "💪"),
            ("Paizuri & Naizuri", "1575368350509305926", "🍒"),
            ("Shortstacks", "1575369174266548344", "📏"),
            ("Yaoi & Boys", "1575135768316477472", "♂️"),
            ("Yuri", "1526456128458985542", "🌸"),
            ("Zoophilia", "1576805028138717225", "🐴"),
        ],
    },
    "music": {
        "title": "🎵 Music",
        "placeholder": "Choose your favorite genres...",
        "roles": [
            ("Vocaloid", "1573812371137372170"),
            ("R&B", "1573812584446955681"),
            ("Rock", "1573812659319742605"),
        ],
    },
}


def _parse_role(entry: tuple) -> tuple[str, str, str | None]:
    if len(entry) == 3:
        return entry[0], entry[1], entry[2]
    return entry[0], entry[1], None


# Auto-built from ROLE_CATEGORIES (excludes BOY_LOVER_ROLE_ID since BOY_EMOJIS handles it)
EMOJI_TRAIT_MAP: dict[str, int] = {
    emoji: int(rid)
    for cat in ROLE_CATEGORIES.values()
    for _, rid, emoji in map(_parse_role, cat["roles"])
    if emoji and int(rid) != BOY_LOVER_ROLE_ID
}

# Emojis that trigger automatic spoiler/blur (auto-built from BLUR_ROLE_ID)
BLUR_EMOJIS: set[str] = {
    emoji for emoji, rid in EMOJI_TRAIT_MAP.items() if rid == BLUR_ROLE_ID
}

# Matches raw social domains AND fixed/alternative embed domains (used for BLUR_ROLE_ID)
SOCIAL_LINK_RE = re.compile(
    r'https?://(?:'
    r'(?:[a-z0-9-]+\.)?(?:twitter\.com|x\.com|cunnyx\.com|fixvx\.com|vxtwitter\.com|fxtwitter\.com|fixupx\.com|twittpr\.com|girlcockx\.com|stupidpenisx\.com)|'
    r'(?:[a-z0-9-]+\.)?(?:tiktok\.com|tnktok\.com|kktiktok\.com|vxtiktok\.com|fxtiktok\.com)|'
    r'(?:[a-z0-9-]+\.)?(?:instagram\.com|oginstagram\.com|toinstagram\.com|ddinstagram\.com|kkinstagram\.com|eeinstagram\.com|vxinstagram\.com)|'
    r'(?:[a-z0-9-]+\.)?(?:reddit\.com|vxreddit\.com|rxddit\.com|ddreddit\.com)'
    r')',
    re.IGNORECASE,
)

# Matches raw TikTok / Instagram / Reddit links handled directly by Relay
RAW_SOCIAL_LINK_RE = re.compile(
    r'https?://(?:'
    r'(?:[a-z0-9-]+\.)?tiktok\.com|'
    r'(?:[a-z0-9-]+\.)?instagram\.com|'
    r'(?:[a-z0-9-]+\.)?reddit\.com'
    r')',
    re.IGNORECASE,
)

# Matches Twitter/X & Twitter-fixer status URLs (incl. /i/web/status/...)
TWEET_URL_RE = re.compile(
    r'https?://(?:[a-z0-9-]+\.)?(?:twitter\.com|x\.com|cunnyx\.com|fixvx\.com|vxtwitter\.com|fxtwitter\.com|fixupx\.com|twittpr\.com|girlcockx\.com|stupidpenisx\.com)/((?:i/web|[^/\s<>|]+))/status/(\d+)[^\s<>|)]*',
    re.IGNORECASE,
)

# Matches raw Twitter/X/cunnyx status URLs that our bot fixes directly (replaces Keto)
RAW_TWEET_URL_RE = re.compile(
    r'https?://(?:[a-z0-9-]+\.)?(?:twitter\.com|x\.com|cunnyx\.com|fixvx\.com)/((?:i/web|[^/\s<>|]+))/status/(\d+)[^\s<>|)]*',
    re.IGNORECASE,
)

TWEET_FIXER_URL_RE = re.compile(
    r'https?://(?:[a-z0-9-]+\.)?(?:fixvx\.com|vxtwitter\.com|fxtwitter\.com|fixupx\.com|twittpr\.com|girlcockx\.com|stupidpenisx\.com)/([^/\s<>|]+)/status/(\d+)[^\s<>|)]*',
    re.IGNORECASE,
)

# Matches tnktok URLs for 18+ fallback detection
TNKTOK_URL_RE = re.compile(r'https?://(?:[a-z0-9-]+\.)?tnktok\.com[^\s<>|)]*', re.IGNORECASE)

DISCORDBOT_UA = "Mozilla/5.0 (compatible; Discordbot/2.0; +https://discordapp.com)"
BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

DEAD_TWEET_KEYWORDS = (
    "failed to scan your link",
    "private/suspended account",
    "deleted tweet",
    "tweet not found",
    "post not found",
    "could not find",
    "post is unavailable",
    "this post is unavailable",
    "account suspended",
    "has been suspended",
    "unable to fetch",
)

# Phrases that indicate tnktok failed / blocked a video due to 18+ or age restrictions
TIKTOK_STRICT_BLOCK_KEYWORDS = (
    "age-restricted",
    "age restricted",
    "age restriction",
    "age gate",
    "sign in to confirm",
    "log in to view",
    "login required",
    "content isn't available",
    "content is unavailable",
    "video is unavailable",
    "blocked",
)

TIKTOK_NO_MEDIA_BLOCK_KEYWORDS = TIKTOK_STRICT_BLOCK_KEYWORDS + (
    "18+",
    "mature",
    "adult",
    "nsfw",
    "sensitive",
    "inappropriate",
    "restricted",
    "unavailable",
    "could not",
    "unable to",
    "failed",
    "error",
)

# Matches nickname blacklists like "Maria [-🦶🩸]"
BLACKLIST_RE = re.compile(r'\[-(.*?)\]')

MIME_MAP = {
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "png": "image/png",
    "gif": "image/gif",
    "webp": "image/webp",
    "mp4": "video/mp4",
    "webm": "video/webm",
}

EMBEDDABLE_MEDIA_EXTS = {"jpg", "jpeg", "png", "gif", "webp", "mp4", "webm", "mov"}

GELBOORU_CACHE_TTL = 60 * 60 * 24 * 7  # 7 days
GELBOORU_CACHE_MAX = 500

SUPPRESS_MAX_ATTEMPTS = 10
SUPPRESS_CHECK_INTERVALS = (1.0, 1.5, 2.5, 5.0)  # Checks at t=1.0s, 2.5s, 5.0s, 10.0s

# ==========================================
# TWITTER / X NATIVE COMPONENTS V2 FIXER
# ==========================================
TWITTER_API_UA = "DiscordRepostBot/1.0"
TWITTER_CACHE_TTL = 60 * 60  # 1 hour (keeps pagination instant)
TWITTER_CACHE_MAX = 200
TWITTER_MEDIA_PER_PAGE = 9
TWITTER_ACCENT_COLOR = 0x1D9BF0        # Outer tweet border (X blue)
TWITTER_QUOTE_ACCENT_COLOR = 0x536471  # Quoted tweet border (muted slate)

# ==========================================
# !m HORIZONTAL IMAGE STITCHING
# ==========================================
TWITTER_STITCH_MAX_HEIGHT = 2048
TWITTER_STITCH_MAX_WIDTH = 8192
TWITTER_STITCH_MAX_IMAGES = 30

# ==========================================
# GEMINI TRANSLATION (requires GEMINI_API_KEY in .env)
# ==========================================
GEMINI_DEFAULT_MODEL = "gemini-helium"
GEMINI_FALLBACK_MODELS = ("gemini-3.5-flash-lite",)
TRANSLATION_CACHE_TTL = 60 * 60  # 1 hour
TRANSLATION_CACHE_MAX = 200

# ==========================================
# GELBOORU SOURCE VALIDATION
# ==========================================
# Gelbooru tags indicating the source URL is broken/wrong
GELBOORU_BAD_SOURCE_TAGS = {
    "bad_id",
    "bad_source",
    "bad_twitter_id",
    "bad_link",
    "bad_pixiv_id",
    "bad_tumblr_id",
    "bad_nico_id",
}

# ==========================================
# GREASEMONKEY 4/4 -> RELAY BATCH API
# ==========================================
GM_CHANNEL_MAP: dict[str, int] = {
    "random": 1518715376848998592,
    "game": 1518715376848998593,
    "anime": 1583778006953107498,
    "irl": 1552620867903823884,
}
GM_DEFAULT_CHANNEL_ID = GM_CHANNEL_MAP["random"]
GM_OWNER_USER_ID = 696563824022782032
GM_MEDIA_ANIME_TAGS = {"mono"}  # media tags that default to anime instead of game

# Greasemonkey media tags -> direct role IDs (can be migrated to emojis later)
GM_MEDIA_ROLE_MAP: dict[str, int] = {
    "fate": 1557308005735727164,
    "poke": 1558776797141925978,
    "zzz": 1532406509810487439,
    "ba": 1572323433960702153,
    "touhou": 1584544347947270285,
    "uma": 1575135905134682143,
    "genshin": 1576805475000000676,
    "mono": 1576446847092920370,
}

# Greasemonkey mod / dynamic / action tags -> !t emojis (matched with blacklist & boy-lover rules)
GM_EMOJI_TAG_MAP: dict[str, str] = {
    # mod
    "4eyes": "\U0001f453",
    "fat": "\U0001f437",
    "brown": "\U0001f90e",
    "old": "\U0001f9d3",
    "athletic": "\U0001f4aa",
    "feet": "\U0001f9b6",
    "futa": "\U0001f346",
    "armpit": "\U0001f573\ufe0f",
    "rule63": "\U0001f500",
    "loli": "\U0001f36d",
    "furry": "\U0001f43e",
    "short": "\U0001f4cf",
    # dynamic
    "zoo": "\U0001f434",
    "boy": "\u2642\ufe0f",
    "incest": "\U0001f9ec",
    "yuri": "\U0001f338",
    # action
    "paizuri": "\U0001f352",
    "blowjob": "\U0001f32c\ufe0f",
    "handjob": "\u270a",
}

# Greasemonkey name tags -> direct user IDs and role IDs
GM_NAME_USER_MAP: dict[str, int] = {
    "rome": 267358167636246529,
    "fran": 656965468338388992,
    "nathan": 535120133128060928,
}
GM_NAME_ROLE_MAP: dict[str, int] = {
    "5sins": 1584193956957261884,
    "5sin": 1584193956957261884,
}
