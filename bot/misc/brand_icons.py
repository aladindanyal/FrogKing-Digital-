"""Automatic Brand Custom-Emoji Matcher powered by `namlc1Emoji` + `IconsEmoji_JABA` + `App_icon_emoji`.

Maps product and category names (English & Arabic aliases) to visually verified
Telegram Premium `icon_custom_emoji_id` values so imported supplier products,
synced items, and new categories automatically display official brand logos.
"""

from __future__ import annotations

import re
from typing import Any, Optional

from sqlalchemy import select

BRAND_EMOJI_PACK_NAME = "namlc1Emoji + IconsEmoji_JABA + App_icon_emoji + ApplicationEmoji + iranNewz + Appicontriswary"

# Ordered from most specific to broader so specific sub-brands (e.g. Antigravity,
# Prime Video, GitHub Copilot, Adobe Illustrator/After Effects/Premiere, Outlook,
# PIA VPN, Apple Music, App Store, Telegram Stars) always match before broader brands
# (Gemini, Amazon, Microsoft, Adobe, Proxy, Apple, Telegram, Email).
# Tuple format: (brand_label, custom_emoji_id, keywords_tuple, prefix_only)
# When prefix_only=True, keyword must appear at the start of the text so phrases
# like "Canva Pro on your Gmail" don't wrongly receive a generic mail icon.
DEFAULT_BRAND_ICON_RULES: list[tuple[str, str, tuple[str, ...], bool]] = [
    # --- Flagship AI Models & Assistants ---
    (
        "Antigravity",
        "6178962311072456422",  # namlc1Emoji #3 — Antigravity rainbow arch
        ("antigravity", "anti-gravity", "anti gravity", "انتي جرافيتي"),
        False,
    ),
    (
        "ChatGPT / OpenAI",
        "5310259124817134249",  # IconsEmoji_JABA #33 — 3D emerald OpenAI knot
        (
            "chatgpt", "chat gpt", "openai", "open ai",
            "gpt-4o", "gpt4o", "gpt-4", "gpt4", "gpt-5", "gpt5",
            "gpt plus", "gpt pro", "gpt team", "gpt business", "gpt go", "gpt edu",
            "gpt otp", "codex", "sora",
            "شات جي بي تي", "تشات جي بي تي", "اوبن اي اي",
        ),
        False,
    ),
    (
        "Claude",
        "5321196473784773037",  # IconsEmoji_JABA #38 — 3D Claude terracotta starburst
        ("claude", "anthropic", "كلود"),
        False,
    ),
    (
        "Google Gemini",
        "5321197740800120767",  # IconsEmoji_JABA #35 — 3D 4-color Google Gemini star
        (
            "gemini", "google ai", "google one", "veo3", "veo 3", "veo",
            "notebooklm", "notebook lm", "google ultra", "google pro",
            "جيميناي", "جيميني", "قوقل اي اي", "جوجل اي اي",
        ),
        False,
    ),
    (
        "Cursor",
        "6273793612715138423",  # namlc1Emoji #17 — Cursor 3D cube
        ("cursor", "كيرسر"),
        False,
    ),
    (
        "Grok / xAI",
        "5319288443153445517",  # IconsEmoji_JABA #36 — 3D Grok slashed ring
        ("grok", "supergrok", "super grok", "xai", "جروك", "غروك"),
        False,
    ),
    (
        "Perplexity",
        "5321199630585732877",  # IconsEmoji_JABA #39 — 3D Perplexity prism
        ("perplexity", "بيربلكستي", "بيربليكسيتي"),
        False,
    ),
    (
        "Midjourney",
        "5310161156613110960",  # IconsEmoji_JABA #37 — 3D Midjourney sailboat
        ("midjourney", "mid journey", "ميدجورني"),
        False,
    ),
    (
        "DeepSeek",
        "6057569608821384517",  # namlc1Emoji #45 — DeepSeek blue whale
        ("deepseek", "deep seek", "ديب سيك"),
        False,
    ),
    (
        "Qwen",
        "6059962850498061099",  # namlc1Emoji #46 — Qwen purple 6-star
        ("qwen", "كوين"),
        False,
    ),
    (
        "Kimi AI",
        "6255849832057938589",  # namlc1Emoji #135 — Kimi K + blue droplet
        ("kimi", "moonshot", "كيمي"),
        False,
    ),
    (
        "Z.ai / GLM",
        "6291558568114004186",  # namlc1Emoji #141 — Z.ai geometric Z
        ("z.ai", "zhipu", "glm-4", "glm4", "chatglm"),
        False,
    ),

    # --- AI Video, Audio, Image & App Builders ---
    (
        "Lovable",
        "6104729848675050039",  # namlc1Emoji #22 — Lovable gradient heart
        ("lovable",),
        False,
    ),
    (
        "Replit",
        "6105050957609968229",  # namlc1Emoji #24 — Replit 3 orange squares
        ("replit",),
        False,
    ),
    (
        "Suno",
        "6174584936238947057",  # namlc1Emoji #4 — Suno orange circle
        ("suno", "سونو"),
        False,
    ),
    (
        "ElevenLabs",
        "6219689196722854904",  # namlc1Emoji #13 — ElevenLabs ||
        ("elevenlabs", "eleven labs", "11labs", "اليفن لابز"),
        False,
    ),
    (
        "Kling AI",
        "6177161027558316737",  # namlc1Emoji #7 — Kling interlocking rings
        ("kling", "كلينج"),
        False,
    ),
    (
        "Runway",
        "6298810706292645760",  # namlc1Emoji #35 — Runway outlined R
        ("runway", "runwayml", "رن واي"),
        False,
    ),
    (
        "HeyGen",
        "6318628415540829579",  # namlc1Emoji #18 — HeyGen geometric diamond
        ("heygen", "hey gen"),
        False,
    ),
    (
        "Higgsfield",
        "6201889194390855235",  # namlc1Emoji #11 — Higgsfield lime squiggle
        ("higgsfield", "higgfield"),
        False,
    ),
    (
        "Krea AI",
        "6321094100430905243",  # namlc1Emoji #20 — Krea KR&A
        ("krea",),
        False,
    ),
    (
        "MiniMax / Hailuo",
        "6320826657112333009",  # namlc1Emoji #21 — MiniMax red waves
        ("minimax", "mini max", "hailuo"),
        False,
    ),
    (
        "OpenArt",
        "6107275003344985788",  # namlc1Emoji #23 — OpenArt black infinity
        ("openart", "open art"),
        False,
    ),
    (
        "Leonardo AI",
        "6133975818591805751",  # namlc1Emoji #27 — Leonardo neon portrait
        ("leonardo", "ليوناردو"),
        False,
    ),
    (
        "GenSpark",
        "6082309311936079345",  # namlc1Emoji #48 — GenSpark double sparkle
        ("genspark", "gen spark"),
        False,
    ),
    (
        "Gamma",
        "6082663389039961048",  # namlc1Emoji #49 — Gamma blue G
        ("gamma", "جاما"),
        False,
    ),
    (
        "Seedance",
        "6082445539708773419",  # namlc1Emoji #50 — Seedance
        ("seedance",),
        False,
    ),
    (
        "Muse AI",
        "6217495168514269020",  # namlc1Emoji #133 — Muse AI blue cursive m
        ("muse ai", "museai", "muse"),
        False,
    ),
    (
        "Granola",
        "6131964704450420501",  # namlc1Emoji #68 — Granola olive spiral G
        ("granola",),
        False,
    ),
    (
        "ChatPRD",
        "6133957217088446991",  # namlc1Emoji #64 — ChatPRD
        ("chatprd",),
        False,
    ),
    (
        "Wispr Flow",
        "6131833836796912125",  # namlc1Emoji #87 — Wispr Flow waveform
        ("wispr",),
        False,
    ),

    # --- Adobe Creative Cloud Suite ---
    (
        "Adobe Illustrator",
        "5354937148451600987",  # IconsEmoji_JABA #50 — 3D Adobe Ai
        ("illustrator", "اليستريتور"),
        False,
    ),
    (
        "Adobe After Effects",
        "5355325791452281549",  # IconsEmoji_JABA #51 — 3D Adobe Ae
        ("after effects", "aftereffects", "افتر افكت"),
        False,
    ),
    (
        "Adobe Premiere Pro",
        "5352591263084330931",  # IconsEmoji_JABA #52 — 3D Adobe Pr
        ("premiere", "بريمير"),
        False,
    ),
    (
        "Adobe InDesign",
        "5363858422590619939",  # ApplicationEmoji #100 — Adobe Id
        ("indesign", "ان ديزاين"),
        False,
    ),
    (
        "Adobe Animate",
        "5363989350373671453",  # ApplicationEmoji #96 — Adobe An
        ("adobe animate",),
        False,
    ),
    (
        "Adobe Audition",
        "5353055291350990546",  # IconsEmoji_JABA #53 — 3D Adobe Au
        ("audition",),
        False,
    ),
    (
        "Adobe / Photoshop",
        "5352556692892564574",  # IconsEmoji_JABA #49 — 3D Adobe Ps
        ("adobe", "photoshop", "creative cloud", "lightroom", "acrobat", "ادوبي", "فوتوشوب"),
        False,
    ),

    # --- Design, 3D, Dev, Cloud & Productivity ---
    (
        "Freepik",
        "6174771823150900241",  # namlc1Emoji #1 — Freepik blue robot
        ("freepik", "فري بيك"),
        False,
    ),
    (
        "Figma",
        "5352668512366115705",  # IconsEmoji_JABA #54 — 3D Figma F
        ("figma", "فيجما"),
        False,
    ),
    (
        "DaVinci Resolve",
        "5364121867294621703",  # ApplicationEmoji #102 — DaVinci Resolve
        ("davinci resolve", "davinci", "دافنشي"),
        False,
    ),
    (
        "Procreate",
        "5364314346253991843",  # ApplicationEmoji #104 — Procreate
        ("procreate",),
        False,
    ),
    (
        "Sketch",
        "5359602676935968589",  # ApplicationEmoji #108 — Sketch diamond
        ("sketch app", "sketch"),
        False,
    ),
    (
        "Cinema 4D",
        "5364105576483668906",  # ApplicationEmoji #112 — Cinema 4D
        ("cinema 4d", "cinema4d", "c4d"),
        False,
    ),
    (
        "ZBrush",
        "5364006925379846491",  # ApplicationEmoji #113 — ZBrush
        ("zbrush",),
        False,
    ),
    (
        "Unity",
        "5364226346669065610",  # ApplicationEmoji #115 — Unity
        ("unity",),
        False,
    ),
    (
        "Unreal Engine",
        "5363863671040657237",  # ApplicationEmoji #116 — Unreal Engine
        ("unreal engine", "unreal"),
        False,
    ),
    (
        "Behance",
        "5346017678198848586",  # ApplicationEmoji #67 — Behance
        ("behance",),
        False,
    ),
    (
        "Dribbble",
        "5346008706012169915",  # ApplicationEmoji #70 — Dribbble
        ("dribbble",),
        False,
    ),
    (
        "ArtStation",
        "5345967461441223890",  # ApplicationEmoji #66 — ArtStation
        ("artstation",),
        False,
    ),
    (
        "DeviantArt",
        "5345845252441784353",  # ApplicationEmoji #69 — DeviantArt
        ("deviantart",),
        False,
    ),
    (
        "GitLab",
        "5346308584923740680",  # ApplicationEmoji #74 — GitLab
        ("gitlab",),
        False,
    ),
    (
        "Visual Studio",
        "5370852523429085514",  # ApplicationEmoji #141 — Visual Studio
        ("visual studio", "vs code", "vscode"),
        False,
    ),
    (
        "Sublime Text",
        "5373054600406382936",  # ApplicationEmoji #140 — Sublime Text
        ("sublime text", "sublime"),
        False,
    ),
    (
        "Slack",
        "5363899233369868662",  # ApplicationEmoji #92 — Slack
        ("slack",),
        False,
    ),
    (
        "Jira",
        "5363810946022131056",  # ApplicationEmoji #90 — Jira
        ("jira", "atlassian"),
        False,
    ),
    (
        "Evernote",
        "5363831115188553043",  # ApplicationEmoji #89 — Evernote
        ("evernote",),
        False,
    ),
    (
        "Dropbox",
        "5372994299065550645",  # ApplicationEmoji #129 — Dropbox
        ("dropbox", "دروب بوكس"),
        False,
    ),
    (
        "MEGA",
        "5373246052868571826",  # ApplicationEmoji #131 — MEGA red M
        ("mega.nz", "mega pro", "mega cloud", "mega"),
        False,
    ),
    (
        "Zoom",
        "5334932883003949665",  # ApplicationEmoji #46 — Zoom zm
        ("zoom", "زوم"),
        False,
    ),
    (
        "Medium",
        "5325647210954637197",  # ApplicationEmoji #15 — Medium
        ("medium",),
        False,
    ),
    (
        "Quora",
        "5327959866159938948",  # ApplicationEmoji #21 — Quora
        ("quora",),
        False,
    ),
    (
        "Upwork",
        "5345818383126384016",  # ApplicationEmoji #80 — Upwork
        ("upwork",),
        False,
    ),
    (
        "Patreon",
        "5345833716159627218",  # ApplicationEmoji #78 — Patreon
        ("patreon",),
        False,
    ),
    (
        "Boosty",
        "5346188613602263703",  # ApplicationEmoji #68 — Boosty
        ("boosty",),
        False,
    ),
    (
        "Ableton Live",
        "5373145666597961572",  # ApplicationEmoji #133 — Ableton
        ("ableton",),
        False,
    ),
    (
        "Cubase",
        "5373054312643575332",  # ApplicationEmoji #134 — Cubase
        ("cubase",),
        False,
    ),
    (
        "Blender",
        "5318801600020509151",  # IconsEmoji_JABA #55 — 3D Blender
        ("blender",),
        False,
    ),
    (
        "Framer",
        "6132084014346937681",  # namlc1Emoji #67 — Framer white F
        ("framer",),
        False,
    ),
    (
        "Notion",
        "6129603885481860870",  # namlc1Emoji #57 — Notion cube N
        ("notion", "نوشن"),
        False,
    ),
    (
        "Mobbin",
        "6131674493510231476",  # namlc1Emoji #76 — Mobbin M
        ("mobbin",),
        False,
    ),
    (
        "Linear",
        "6134000510358789940",  # namlc1Emoji #74 — Linear striped circle
        ("linear",),
        False,
    ),
    (
        "n8n",
        "6133957427541843855",  # namlc1Emoji #77 — n8n pink nodes
        ("n8n",),
        False,
    ),
    (
        "PostHog",
        "6133923175177657835",  # namlc1Emoji #79 — PostHog hedgehog
        ("posthog", "post hog"),
        False,
    ),
    (
        "Railway",
        "6131830684290916405",  # namlc1Emoji #81 — Railway train circle
        ("railway",),
        False,
    ),
    (
        "Resend",
        "6131870047666185981",  # namlc1Emoji #82 — Resend bold R
        ("resend",),
        False,
    ),
    (
        "Supabase",
        "6132184989028064930",  # namlc1Emoji #84 — Supabase green bolt
        ("supabase",),
        False,
    ),
    (
        "Intercom",
        "6131688112851529046",  # namlc1Emoji #71 — Intercom bars + smile
        ("intercom",),
        False,
    ),
    (
        "GitHub",
        "5319084384962248505",  # IconsEmoji_JABA #32 — 3D crisp GitHub Octocat
        ("github", "جيت هب", "جيتهاب"),
        False,
    ),
    (
        "AWS",
        "6165430625764386697",  # namlc1Emoji #113 — AWS smile
        ("aws", "amazon web services"),
        False,
    ),
    (
        "Hostinger",
        "6131816893150929122",  # namlc1Emoji #70 — Hostinger purple H
        ("hostinger", "هوستنجر"),
        False,
    ),
    (
        "AutoDesk",
        "6305045014531548800",  # namlc1Emoji #38 — AutoDesk folded A
        ("autodesk", "autocad", "revit", "3ds max", "اوتوكاد", "اوتوديسك"),
        False,
    ),
    (
        "Outlook / Hotmail",
        "6127473392724485480",  # namlc1Emoji #56 — Outlook blue envelope
        ("outlook", "hotmail", "اوتلوك"),
        False,
    ),
    (
        "Microsoft 365 / Copilot",
        "6129626739002843705",  # namlc1Emoji #62 — Microsoft 365 Copilot ribbon
        (
            "microsoft 365", "office 365", "office365", "m365",
            "copilot", "onedrive", "مايكروسوفت 365", "اوفيس",
        ),
        False,
    ),
    (
        "Windows / Microsoft",
        "6168220185548301591",  # namlc1Emoji #121 — Windows 4 blue panes
        ("windows", "microsoft", "win10", "win11", "win 10", "win 11", "ويندوز", "مايكروسوفت"),
        False,
    ),

    # --- Learning, Writing & Photo/Video Editing ---
    (
        "Grammarly",
        "6145718546941878479",  # namlc1Emoji #100 — Grammarly teal G
        ("grammarly", "جرامرلي"),
        False,
    ),
    (
        "Duolingo",
        "6127504264949408331",  # namlc1Emoji #60 — Super Duolingo owl
        ("duolingo", "ديولينجو", "دولينجو"),
        False,
    ),
    (
        "ELSA Speak",
        "6145211659196572254",  # namlc1Emoji #98 — ELSA blue cursive e
        ("elsa speak", "elsa"),
        False,
    ),
    (
        "Quizlet",
        "6127454473393547001",  # namlc1Emoji #63 — Quizlet blue Q
        ("quizlet", "كويزلت"),
        False,
    ),
    (
        "Kahoot",
        "6129601746588149417",  # namlc1Emoji #54 — Kahoot purple K!
        ("kahoot", "كاهوت"),
        False,
    ),
    (
        "Udemy",
        "6165898059940111443",  # namlc1Emoji #110 — Udemy u^
        ("udemy", "يوديمي"),
        False,
    ),
    (
        "Skillshare",
        "6165884462073652000",  # namlc1Emoji #117 — Skillshare SK.
        ("skillshare", "skill share"),
        False,
    ),
    (
        "Coursera",
        "6334315444287053425",  # namlc1Emoji #143 — Coursera blue circle C
        ("coursera", "كورسيرا"),
        False,
    ),
    (
        "iLovePDF",
        "6206155660283879718",  # namlc1Emoji #131 — I ❤️ PDF
        ("ilovepdf", "i love pdf"),
        False,
    ),
    (
        "CapCut",
        "5846044668516638098",  # App_icon_emoji #99 — Animated CapCut
        ("capcut", "cap cut", "كاب كت", "كاب كات"),
        False,
    ),
    (
        "Picsart",
        "6001160380234075917",  # App_icon_emoji #111 — Picsart P
        ("picsart", "pics art", "بيكس ارت"),
        False,
    ),
    (
        "InShot",
        "5960846129271672140",  # App_icon_emoji #101 — InShot
        ("inshot", "in shot"),
        False,
    ),
    (
        "KineMaster",
        "5960952872093879469",  # App_icon_emoji #102 — KineMaster
        ("kinemaster", "kine master"),
        False,
    ),
    (
        "CamScanner",
        "5963050585660853727",  # App_icon_emoji #118 — CamScanner CS
        ("camscanner", "cam scanner"),
        False,
    ),
    (
        "PixelLab",
        "5960785729146588584",  # App_icon_emoji #114 — PixelLab P
        ("pixellab", "pixel lab"),
        False,
    ),
    (
        "Photoroom",
        "6165433627946524386",  # namlc1Emoji #115 — Photoroom purple P
        ("photoroom", "photo room"),
        False,
    ),
    (
        "Meitu",
        "6177045544477662408",  # namlc1Emoji #2 — Meitu pink MT
        ("meitu",),
        False,
    ),
    (
        "Alight Motion",
        "6287057966373805879",  # namlc1Emoji #136 — Alight Motion mint swirl
        ("alight motion", "alightmotion"),
        False,
    ),

    # --- VPN, Privacy, Proxy & Servers ---
    (
        "NordVPN",
        "6174491980261763426",  # namlc1Emoji #8 — NordVPN blue mountain
        ("nordvpn", "nord vpn", "نورد في بي ان"),
        False,
    ),
    (
        "Surfshark",
        "6176797656145206338",  # namlc1Emoji #9 — Surfshark teal S
        ("surfshark", "surf shark", "سيرف شارك"),
        False,
    ),
    (
        "PIA VPN",
        "6165629628779078054",  # namlc1Emoji #111 — PIA green smiley padlock
        ("pia vpn", "piavpn", "private internet access"),
        False,
    ),
    (
        "Hotspot Shield",
        "6165844995619170591",  # namlc1Emoji #119 — Hotspot Shield blue shield
        ("hotspot shield", "hotspotshield"),
        False,
    ),
    (
        "Norton",
        "6165429852670272977",  # namlc1Emoji #116 — Norton yellow checkmark
        ("norton", "نورتون"),
        False,
    ),
    (
        "GPM Login",
        "6165960702038122420",  # namlc1Emoji #104 — GPM Login detective
        ("gpm login", "gpmlogin", "gpm"),
        False,
    ),
    (
        "V2Ray",
        "5965107454088843648",  # iranNewz #23 — V2ray
        ("v2ray", "vless", "vmess"),
        False,
    ),
    (
        "VPN",
        "5794362687093740845",  # iranNewz #104 — Animated VPN badge
        ("vpn", "في بي ان"),
        False,
    ),
    (
        "Proxy / IP",
        "6167910724564690649",  # namlc1Emoji #114 — IP green arc
        ("proxy", "9proxy", "iproyal", "ipvanish", "residential ip", "pia s5", "بروكسي"),
        False,
    ),
    (
        "VPS / Server",
        "6165752086886622991",  # namlc1Emoji #112 — Blue server racks
        ("vps", "rdp", "cloud server", "سيرفر"),
        False,
    ),

    # --- Streaming, Music & Entertainment ---
    (
        "Disney+",
        "5332394707655869572",  # ApplicationEmoji #49 — Disney+
        ("disney+", "disney plus", "disney", "ديزني"),
        False,
    ),
    (
        "HBO Max",
        "5346319945112240722",  # ApplicationEmoji #54 — Max / HBO Max
        ("hbo max", "hbomax", "hbo"),
        False,
    ),
    (
        "Hulu",
        "5346024142124633117",  # ApplicationEmoji #50 — Hulu
        ("hulu", "هولو"),
        False,
    ),
    (
        "Paramount+",
        "5346134750417403743",  # ApplicationEmoji #56 — Paramount+
        ("paramount+", "paramount plus", "paramount"),
        False,
    ),
    (
        "Peacock",
        "5345799562579688546",  # ApplicationEmoji #57 — Peacock
        ("peacock",),
        False,
    ),
    (
        "IMDb",
        "5346242859039209592",  # ApplicationEmoji #51 — IMDb
        ("imdb",),
        False,
    ),
    (
        "Vimeo",
        "5334764984142412896",  # ApplicationEmoji #34 — Vimeo
        ("vimeo",),
        False,
    ),
    (
        "Shazam",
        "5346259862814734771",  # ApplicationEmoji #62 — Shazam
        ("shazam",),
        False,
    ),
    (
        "Kick",
        "5346284438617604231",  # ApplicationEmoji #75 — Kick
        ("kick.com", "kick"),
        False,
    ),
    (
        "Bilibili",
        "4981020486822528926",  # Appicontriswary #7 — Bilibili
        ("bilibili",),
        False,
    ),
    (
        "Tencent Video",
        "4981422972502804900",  # Appicontriswary #8 — Tencent Video
        ("tencent video", "wetv"),
        False,
    ),
    (
        "Netflix",
        "5366477429223209600",  # IconsEmoji_JABA #67 — 3D Netflix red N
        ("netflix", "نتفلكس", "نتفليكس"),
        False,
    ),
    (
        "Spotify",
        "5233578612665375810",  # IconsEmoji_JABA #68 — 3D Spotify green
        ("spotify", "سبوتيفاي"),
        False,
    ),
    (
        "YouTube",
        "5321505140199418151",  # IconsEmoji_JABA #16 — 3D classic red YouTube
        ("youtube", "yt premium", "yt music", "يوتيوب"),
        False,
    ),
    (
        "Prime Video",
        "6287362625583981184",  # namlc1Emoji #137 — Prime Video blue square
        ("prime video", "amazon prime video", "برايم فيديو"),
        False,
    ),
    (
        "Amazon Prime",
        "6203797504195044333",  # namlc1Emoji #132 — Amazon Prime white square
        ("amazon prime", "prime", "برايم"),
        False,
    ),
    (
        "Amazon",
        "5319204558147188648",  # IconsEmoji_JABA #71 — 3D Amazon a
        ("amazon", "امازون"),
        False,
    ),
    (
        "Apple Music",
        "5318890501548570977",  # IconsEmoji_JABA #69 — 3D Apple Music pink
        ("apple music", "ابل ميوزك"),
        False,
    ),
    (
        "SoundCloud",
        "5366186127361326004",  # IconsEmoji_JABA #70 — 3D SoundCloud orange
        ("soundcloud", "sound cloud", "ساوند كلاود"),
        False,
    ),
    (
        "iQIYI",
        "6165677491894624269",  # namlc1Emoji #108 — iQIYI green square
        ("iqiyi",),
        False,
    ),
    (
        "Youku",
        "6174919776184311543",  # namlc1Emoji #124 — Youku
        ("youku",),
        False,
    ),
    (
        "DramaLand",
        "6195079369124224749",  # namlc1Emoji #127 — DramaLand
        ("dramaland", "drama land"),
        False,
    ),
    (
        "Twitch",
        "5233333563306301418",  # IconsEmoji_JABA #27 — 3D purple Twitch
        ("twitch", "تويتش"),
        False,
    ),
    (
        "OnlyFans",
        "5318987271456717350",  # IconsEmoji_JABA #28 — 3D OnlyFans
        ("onlyfans", "only fans"),
        False,
    ),

    # --- Social Media, Messaging & Ecosystems ---
    (
        "Telegram Stars",
        "5235511004351190835",  # IconsEmoji_JABA #111 — 3D Telegram Star
        ("telegram stars", "telegram star", "tg stars", "tg star", "نجوم تلغرام", "نجوم تيليجرام"),
        False,
    ),
    (
        "Telegram",
        "5364125616801073577",  # IconsEmoji_JABA #23 — 3D Telegram plane
        ("telegram", "تلغرام", "تيليجرام", "تليجرام"),
        False,
    ),
    (
        "Discord",
        "5233582387941630314",  # IconsEmoji_JABA #26 — 3D blurple Discord
        ("discord", "nitro", "ديسكورد", "نيترو"),
        False,
    ),
    (
        "Instagram",
        "5364310996179503764",  # IconsEmoji_JABA #18 — 3D Instagram
        ("instagram", "insta", "انستقرام", "انستا", "انستغرام"),
        False,
    ),
    (
        "TikTok",
        "5391044040860906456",  # IconsEmoji_JABA #19 — 3D TikTok
        ("tiktok", "tik tok", "تيك توك", "تيكتوك"),
        False,
    ),
    (
        "Facebook",
        "5389064576333527180",  # IconsEmoji_JABA #17 — 3D Facebook f
        ("facebook", "فيسبوك"),
        False,
    ),
    (
        "LinkedIn",
        "5321272434576355870",  # IconsEmoji_JABA #31 — 3D LinkedIn in
        ("linkedin", "linked in", "لينكد ان", "لينكدان"),
        False,
    ),
    (
        "X / Twitter",
        "5233376087777501917",  # IconsEmoji_JABA #21 — 3D X
        ("twitter", "x premium", "تويتر"),
        False,
    ),
    (
        "Threads",
        "5233449944035123527",  # IconsEmoji_JABA #22 — 3D Threads
        ("threads", "ثريدز"),
        False,
    ),
    (
        "WhatsApp",
        "5233354831984353090",  # IconsEmoji_JABA #24 — 3D WhatsApp
        ("whatsapp", "whats app", "واتساب", "واتس اب"),
        False,
    ),
    (
        "Messenger",
        "5323687726615119535",  # ApplicationEmoji #16 — Messenger
        ("messenger", "ماسنجر"),
        False,
    ),
    (
        "Signal",
        "5328050550099427291",  # ApplicationEmoji #23 — Signal
        ("signal",),
        False,
    ),
    (
        "Skype",
        "5328175271654736902",  # ApplicationEmoji #24 — Skype
        ("skype",),
        False,
    ),
    (
        "LINE",
        "5323608076446613036",  # ApplicationEmoji #14 — LINE
        ("line app", "line"),
        False,
    ),
    (
        "KakaoTalk",
        "5334933574493683027",  # ApplicationEmoji #11 — KakaoTalk
        ("kakaotalk", "kakao"),
        False,
    ),
    (
        "WeChat",
        "5332524123610430820",  # ApplicationEmoji #37 — WeChat
        ("wechat", "we chat"),
        False,
    ),
    (
        "QQ",
        "5328064671951896068",  # ApplicationEmoji #20 — QQ
        ("qq account", "qq"),
        False,
    ),
    (
        "Weibo",
        "5332823323917173335",  # ApplicationEmoji #38 — Weibo
        ("weibo",),
        False,
    ),
    (
        "Xiaohongshu",
        "5334707727933390944",  # ApplicationEmoji #42 — Xiaohongshu / RedNote
        ("xiaohongshu", "rednote"),
        False,
    ),
    (
        "VK",
        "5334853932915114338",  # ApplicationEmoji #35 — VK
        ("vkontakte", "vk"),
        False,
    ),
    (
        "Tinder",
        "5328029650788563621",  # ApplicationEmoji #29 — Tinder
        ("tinder", "تندر"),
        False,
    ),
    (
        "Bumble",
        "5323764984486837459",  # ApplicationEmoji #3 — Bumble
        ("bumble",),
        False,
    ),
    (
        "Tumblr",
        "5328242556612395440",  # ApplicationEmoji #31 — Tumblr
        ("tumblr",),
        False,
    ),
    (
        "Airbnb",
        "5366068097365066701",  # ApplicationEmoji #88 — Airbnb
        ("airbnb",),
        False,
    ),
    (
        "Trip.com",
        "4978775623381027071",  # Appicontriswary #69 — Trip.com
        ("trip.com",),
        False,
    ),
    (
        "Taobao",
        "5006227168846414560",  # Appicontriswary #26 — Taobao
        ("taobao",),
        False,
    ),
    (
        "Alipay",
        "5008486974479139770",  # Appicontriswary #1 — Alipay
        ("alipay",),
        False,
    ),
    (
        "GCash",
        "5005845367728638194",  # Appicontriswary #42 — GCash
        ("gcash",),
        False,
    ),
    (
        "Firefox",
        "5362034259785694259",  # ApplicationEmoji #123 — Firefox
        ("firefox",),
        False,
    ),
    (
        "Opera",
        "5361963895336485277",  # ApplicationEmoji #124 — Opera
        ("opera",),
        False,
    ),
    (
        "Microsoft Edge",
        "5359503252738029857",  # ApplicationEmoji #122 — Edge
        ("microsoft edge",),
        False,
    ),
    (
        "Safari",
        "5361575381184823162",  # ApplicationEmoji #125 — Safari
        ("safari",),
        False,
    ),
    (
        "Viber",
        "5235445265581755428",  # IconsEmoji_JABA #25 — 3D Viber
        ("viber", "فايبر"),
        False,
    ),
    (
        "Pinterest",
        "5368456936700263949",  # IconsEmoji_JABA #30 — 3D Pinterest
        ("pinterest", "بنترست"),
        False,
    ),
    (
        "Reddit",
        "5319276623403458717",  # IconsEmoji_JABA #29 — 3D Reddit
        ("reddit", "ريدت"),
        False,
    ),
    (
        "Snapchat",
        "6134417714891989288",  # namlc1Emoji #83 — Snapchat ghost
        ("snapchat", "سناب شات", "سناب"),
        False,
    ),
    (
        "Meta",
        "6228911135752463657",  # namlc1Emoji #134 — Meta blue infinity
        ("meta verified", "meta ai", "meta"),
        False,
    ),
    (
        "App Store / iOS",
        "5366400016732666411",  # IconsEmoji_JABA #66 — 3D App Store
        ("app store", "appstore", "itunes", "اب ستور"),
        False,
    ),
    (
        "Apple / iCloud",
        "5318795767454923927",  # IconsEmoji_JABA #57 — 3D Apple
        ("icloud", "apple tv", "apple one", "apple id", "apple", "ايكلاود", "ابل"),
        False,
    ),
    (
        "Google Play",
        "5366085865644768099",  # IconsEmoji_JABA #65 — 3D Google Play
        ("google play", "play store", "جوجل بلاي", "قوقل بلاي"),
        False,
    ),
    (
        "Samsung",
        "5319228768877839193",  # IconsEmoji_JABA #58 — 3D Samsung S
        ("samsung", "سامسونج"),
        False,
    ),
    (
        "Xiaomi",
        "5318880657483527901",  # IconsEmoji_JABA #59 — 3D Xiaomi mi
        ("xiaomi", "شاومي"),
        False,
    ),
    (
        "Google Drive",
        "5848345667180700493",  # App_icon_emoji #57 — Animated Google Drive
        ("google drive", "gdrive", "جوجل درايف", "قوقل درايف"),
        False,
    ),
    (
        "Google Chrome",
        "5847996941606068309",  # App_icon_emoji #30 — Animated Chrome
        ("google chrome", "chrome"),
        False,
    ),
    (
        "Huawei",
        "5961041996960238664",  # App_icon_emoji #122 — Huawei
        ("huawei", "هواوي"),
        False,
    ),
    (
        "Android",
        "5332560480508591604",  # IconsEmoji_JABA #153 — Android green
        ("android", "اندرويد"),
        False,
    ),
    (
        "AliExpress",
        "5366328015900914335",  # IconsEmoji_JABA #72 — 3D AliExpress
        ("aliexpress", "ali express", "علي اكسبريس"),
        False,
    ),

    # --- Gaming ---
    (
        "PlayStation",
        "5363934885893389858",  # IconsEmoji_JABA #60 — 3D PlayStation
        ("playstation", "ps plus", "psplus", "psn", "بلايستيشن"),
        False,
    ),
    (
        "Xbox",
        "5366104999724072406",  # IconsEmoji_JABA #61 — 3D Xbox
        ("xbox", "game pass", "gamepass", "اكس بوكس"),
        False,
    ),
    (
        "Steam",
        "5318801707394695066",  # IconsEmoji_JABA #62 — 3D Steam
        ("steam", "ستيم"),
        False,
    ),
    (
        "Minecraft",
        "5318972157466801772",  # IconsEmoji_JABA #63 — 3D Minecraft
        ("minecraft", "ماينكرافت"),
        False,
    ),
    (
        "Dota 2",
        "5319133596697524570",  # IconsEmoji_JABA #64 — 3D Dota 2
        ("dota 2", "dota2", "dota"),
        False,
    ),
    (
        "Roblox",
        "6129532198182723368",  # namlc1Emoji #61 — Roblox blue square
        ("roblox", "robux", "روبلوكس"),
        False,
    ),

    # --- Crypto, Exchanges, Wallets & Finance ---
    (
        "TradingView",
        "5397613502577785079",  # IconsEmoji_JABA #141 — 3D trading chart
        ("tradingview", "trading view", "تريدنج فيو"),
        False,
    ),
    (
        "Binance",
        "5388622778817589921",  # IconsEmoji_JABA #75 — 3D Binance
        ("binance", "بينانس"),
        False,
    ),
    (
        "Bybit",
        "5472387796574418157",  # IconsEmoji_JABA #76 — 3D Bybit
        ("bybit", "بايبت"),
        False,
    ),
    (
        "OKX",
        "5319005477823083314",  # IconsEmoji_JABA #77 — 3D OKX
        ("okx",),
        False,
    ),
    (
        "Kraken",
        "5472247956734227662",  # IconsEmoji_JABA #78 — 3D Kraken
        ("kraken",),
        False,
    ),
    (
        "KuCoin",
        "5364295555772074912",  # IconsEmoji_JABA #79 — 3D KuCoin
        ("kucoin",),
        False,
    ),
    (
        "Coinbase",
        "5393583096677286721",  # IconsEmoji_JABA #80 — 3D Coinbase
        ("coinbase",),
        False,
    ),
    (
        "Gate.io",
        "5472167666615597923",  # IconsEmoji_JABA #81 — 3D Gate.io
        ("gate.io", "gateio"),
        False,
    ),
    (
        "BingX",
        "5363975280060812479",  # IconsEmoji_JABA #82 — 3D BingX
        ("bingx",),
        False,
    ),
    (
        "MEXC",
        "5364247984714305576",  # IconsEmoji_JABA #84 — 3D MEXC
        ("mexc",),
        False,
    ),
    (
        "Bitget",
        "5364066964727678118",  # IconsEmoji_JABA #85 — 3D Bitget
        ("bitget",),
        False,
    ),
    (
        "Crypto.com",
        "5364325478809226894",  # IconsEmoji_JABA #86 — 3D Crypto.com
        ("crypto.com",),
        False,
    ),
    (
        "MetaMask",
        "5361727573350961075",  # IconsEmoji_JABA #90 — 3D MetaMask
        ("metamask",),
        False,
    ),
    (
        "Trust Wallet",
        "5471873663219284417",  # IconsEmoji_JABA #91 — 3D Trust Wallet
        ("trust wallet", "trustwallet"),
        False,
    ),
    (
        "Tonkeeper",
        "5276081871019591962",  # IconsEmoji_JABA #92 — 3D Tonkeeper
        ("tonkeeper",),
        False,
    ),
    (
        "PayPal",
        "5388595952451859597",  # IconsEmoji_JABA #103 — 3D PayPal
        ("paypal", "بايبال"),
        False,
    ),
    (
        "Visa",
        "5389078268689265131",  # IconsEmoji_JABA #101 — 3D Visa
        ("visa", "فيزا"),
        False,
    ),
    (
        "Mastercard",
        "5389025565145576654",  # IconsEmoji_JABA #102 — 3D Mastercard
        ("mastercard", "ماستركارد"),
        False,
    ),
    (
        "TRON",
        "5310212030500726985",  # IconsEmoji_JABA #47 — 3D TRON
        ("tron", "trx"),
        False,
    ),
    (
        "MB Bank",
        "6136709380592116608",  # namlc1Emoji #94 — MB Bank
        ("mb bank", "mbbank"),
        False,
    ),

    # --- Google & Mail-only products (prefix-only so "Canva on your Gmail" never falsely matches) ---
    (
        "Gmail",
        "5846018817108486608",  # App_icon_emoji #32 — Gmail crisp M envelope
        ("gmail", "mail / gmail", "gmail / mail", "google mail", "googlemail", "جيميل"),
        True,
    ),
    (
        "Google",
        "5321244246705989720",  # IconsEmoji_JABA #56 — 3D Google G
        ("google workspace", "google cloud", "google", "قوقل", "جوجل"),
        True,
    ),
    (
        "Email / Mail",
        "6066553215820767825",  # namlc1Emoji #144 — Animated envelopes
        ("edu mail", "edumail", "email account", "mail account", "temp mail", "ايميل"),
        True,
    ),
]


def _compile_keyword_pattern(kw: str, *, prefix_only: bool) -> re.Pattern[str]:
    escaped = re.escape(kw)
    is_latin = bool(re.search(r"[a-zA-Z]", kw))
    if prefix_only:
        # Must start the cleaned title (allowing leading emoji/punctuation/spaces)
        if is_latin:
            return re.compile(r"^[^a-zA-Z0-9\u0600-\u06FF]*" + escaped + r"(?![a-zA-Z])", re.IGNORECASE)
        return re.compile(r"^[^a-zA-Z0-9\u0600-\u06FF]*" + escaped)

    if not is_latin:
        # Arabic / non-Latin brand alias
        return re.compile(r"(?<![\u0600-\u06FF])" + escaped + r"(?![\u0600-\u06FF])")

    # Short/mixed codes (e.g. aws, gpm, n8n, vps, rdp, trx, xai, z.ai, veo, m365, okx) use
    # strict alphanumeric boundaries; longer purely-alphabetic brand names allow trailing
    # version digits (e.g. "ChatGPT5", "Gemini2.5", "Claude3", "Grok3", "Kling2").
    if len(kw) <= 3 or any(ch.isdigit() or ch in ".-" for ch in kw):
        return re.compile(r"(?<![a-zA-Z0-9])" + escaped + r"(?![a-zA-Z0-9])", re.IGNORECASE)
    return re.compile(r"(?<![a-zA-Z])" + escaped + r"(?![a-zA-Z])", re.IGNORECASE)


_COMPILED_RULES: list[tuple[str, str, list[re.Pattern[str]]]] = [
    (label, eid, [_compile_keyword_pattern(kw, prefix_only=prefix_only) for kw in kws])
    for label, eid, kws, prefix_only in DEFAULT_BRAND_ICON_RULES
]


def match_brand_icon_with_label(*texts: Optional[str]) -> tuple[Optional[str], Optional[str]]:
    """Return `(custom_emoji_id, brand_label)` for the first matching brand rule across texts."""
    candidates = [str(t).strip() for t in texts if t and str(t).strip()]
    if not candidates:
        return None, None

    for label, eid, patterns in _COMPILED_RULES:
        for text in candidates:
            for pat in patterns:
                if pat.search(text):
                    return eid, label
    return None, None


def match_brand_icon(*texts: Optional[str]) -> Optional[str]:
    """Return a Telegram Premium `custom_emoji_id` matching a brand name, or `None`."""
    eid, _ = match_brand_icon_with_label(*texts)
    return eid


def resolve_item_brand_emoji(item: Any, inherited_cat_emoji: Optional[str] = None) -> Optional[str]:
    """Resolve the best Custom Emoji ID for a product row in live Telegram keyboards.

    Precedence:
    1. Explicit `icon_custom_emoji_id` stored on the product (manual override always wins)
    2. Exact brand match from the product's own name (great for mixed categories like 'AI Tools')
    3. Inherited icon from parent/ancestor category (great for single-brand categories like 'ChatGPT')
    """
    explicit = str(getattr(item, "icon_custom_emoji_id", "") or "").strip()
    if explicit.isdigit():
        return explicit

    raw_name = item[1] if isinstance(item, (tuple, list)) and len(item) > 1 else getattr(item, "name", None)
    matched = match_brand_icon(
        raw_name,
        getattr(item, "name_en", None),
        getattr(item, "name_ar", None),
    )
    if matched:
        return matched

    inh = str(inherited_cat_emoji or "").strip()
    if inh.isdigit():
        return inh
    return None


def resolve_category_brand_emoji(cat: Any) -> Optional[str]:
    """Resolve the best Custom Emoji ID for a category row in live Telegram keyboards."""
    explicit = str(getattr(cat, "icon_custom_emoji_id", "") or "").strip()
    if explicit.isdigit():
        return explicit
    raw_name = cat[1] if isinstance(cat, (tuple, list)) and len(cat) > 1 else getattr(cat, "name", None)
    return match_brand_icon(
        raw_name,
        getattr(cat, "name_en", None),
        getattr(cat, "name_ar", None),
    )


def format_brand_icon_html(emoji_id: Optional[str], fallback: str = "📦") -> str:
    """Return a Telegram HTML `<tg-emoji>` tag if emoji_id is valid, else the fallback glyph."""
    eid = str(emoji_id or "").strip()
    if eid.isdigit():
        return f'<tg-emoji emoji-id="{eid}">{fallback}</tg-emoji>'
    return fallback


# Default Telegram Premium 3D Icons for Main Menu Buttons (verified from IconsEmoji_JABA)
DEFAULT_MAIN_MENU_ICONS: dict[str, str] = {
    "shop": "5309801015015405183",           # #6  — 3D Shop storefront
    "wallet": "5276137490846075469",         # #95 — 3D Wallet
    "popular_deals": "5332336747072208845",  # #167 — 3D Fire 🔥
    "coupons": "5309849913218071967",        # #5  — 3D Gift box
    "referrals": "5470041305616759456",      # #174 — 3D Luxury Gift
    "recover_order": "5233732076141828188",  # #4  — 3D Lightning ⚡
    "profile": "5310170944843579391",        # #7  — 3D Profile avatar
    "language": "5332618260703624145",       # #157 — 3D Globe 🌐
    "support": "5332531536723984111",        # #159 — 3D Support 📞
    "terms": "5332679880599418983",          # #155 — 3D Info ℹ️
    "promo": "5233537411044107383",          # #3  — 3D Star ⭐️
    "admin": "5366231924597604153",          # #160 — 3D Gear ⚙️
}


async def auto_apply_main_menu_icons(*, overwrite_existing: bool = False) -> dict[str, int]:
    """Populate MainMenuButtonSettings.icon_custom_emoji_id with verified 3D icons (only empty by default)."""
    from bot.database import Database
    from bot.database.models.main import MainMenuButtonSettings

    updated = 0
    total = 0
    async with Database().session() as s:
        rows = list((await s.execute(select(MainMenuButtonSettings))).scalars().all())
        total = len(rows)
        for btn in rows:
            existing = str(btn.icon_custom_emoji_id or "").strip()
            if existing.isdigit() and not overwrite_existing:
                continue
            eid = DEFAULT_MAIN_MENU_ICONS.get(str(btn.action_key or "").strip().lower())
            if eid and eid != existing:
                btn.icon_custom_emoji_id = eid
                updated += 1
        if updated:
            await s.commit()
    return {"total": total, "updated": updated}


async def auto_apply_brand_icons_to_store(*, overwrite_existing: bool = False) -> dict[str, Any]:
    """Auto-assign brand Custom Emoji IDs to existing Categories and Goods in PostgreSQL.

    By default (`overwrite_existing=False`), preserves any icon already set manually
    by the store owner and only fills empty icons.
    """
    from bot.database import Database
    from bot.database.methods.read import invalidate_category_cache, invalidate_item_cache
    from bot.database.models.main import Categories, Goods

    cats_updated = 0
    goods_updated = 0
    cats_total = 0
    goods_total = 0
    matched_brands: dict[str, int] = {}
    touched_cat_names: list[str] = []
    touched_item_names: list[str] = []

    async with Database().session() as s:
        cats = list(
            (await s.execute(select(Categories).order_by(Categories.display_order.asc(), Categories.id.asc())))
            .scalars()
            .all()
        )
        cats_total = len(cats)

        # Pass 1: match Categories
        cat_by_id: dict[int, Categories] = {int(c.id): c for c in cats}
        for c in cats:
            existing = str(c.icon_custom_emoji_id or "").strip()
            if existing.isdigit() and not overwrite_existing:
                continue
            eid, brand = match_brand_icon_with_label(c.name, c.name_en, c.name_ar)
            if eid and eid != existing:
                c.icon_custom_emoji_id = eid
                cats_updated += 1
                touched_cat_names.append(c.name)
                if brand:
                    matched_brands[brand] = matched_brands.get(brand, 0) + 1

        # Build effective category icon lookup (walking up parent chain)
        def _effective_cat_icon(cid: Optional[int]) -> Optional[str]:
            cur = cid
            seen: set[int] = set()
            while cur is not None and cur not in seen and cur in cat_by_id:
                seen.add(cur)
                obj = cat_by_id[cur]
                eid_val = str(obj.icon_custom_emoji_id or "").strip()
                if eid_val.isdigit():
                    return eid_val
                cur = int(obj.parent_id) if obj.parent_id is not None else None
            return None

        # Pass 2: match Goods (product name first, then category inheritance)
        goods_rows = list((await s.execute(select(Goods).order_by(Goods.id.asc()))).scalars().all())
        goods_total = len(goods_rows)
        for g in goods_rows:
            existing = str(g.icon_custom_emoji_id or "").strip()
            if existing.isdigit() and not overwrite_existing:
                continue
            eid, brand = match_brand_icon_with_label(g.name, g.name_en, g.name_ar)
            if not eid and g.category_id is not None:
                eid = _effective_cat_icon(int(g.category_id))
            if eid and eid != existing:
                g.icon_custom_emoji_id = eid
                goods_updated += 1
                touched_item_names.append(g.name)
                if brand:
                    matched_brands[brand] = matched_brands.get(brand, 0) + 1

        if cats_updated or goods_updated:
            await s.commit()

    for cname in touched_cat_names:
        try:
            await invalidate_category_cache(cname)
        except Exception:
            pass
    for iname in touched_item_names:
        try:
            await invalidate_item_cache(iname)
        except Exception:
            pass

    return {
        "pack": BRAND_EMOJI_PACK_NAME,
        "supported_brands": len(DEFAULT_BRAND_ICON_RULES),
        "cats_total": cats_total,
        "cats_updated": cats_updated,
        "goods_total": goods_total,
        "goods_updated": goods_updated,
        "matched_brands": matched_brands,
    }
