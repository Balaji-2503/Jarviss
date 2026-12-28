"""
JARVIS - A cross-platform, voice + text AI assistant.

This is a "batteries-optional" assistant: every heavy dependency is imported
lazily/optionally so JARVIS still starts (in text mode at minimum) even when a
library or API key is missing. Missing capabilities are reported instead of
crashing the whole program.

Run:
    python jarvis.py            # auto: voice if a mic + speech libs exist, else text
    python jarvis.py --text     # force text mode (no microphone needed)
    python jarvis.py --voice    # force voice mode
    python jarvis.py --no-gui   # don't open the Tk status window

Configuration lives in a `.env` file (see `.env.example`).
"""

import os
import sys
import json
import time
import random
import secrets
import string
import platform
import datetime
import argparse
import threading
import webbrowser

# --------------------------------------------------------------------------
# Optional dependencies. Each is guarded so a missing package never prevents
# JARVIS from starting; the relevant feature simply reports being unavailable.
# --------------------------------------------------------------------------
def _try_import(name):
    try:
        return __import__(name)
    except Exception:
        return None


requests = _try_import("requests")

try:
    from dotenv import load_dotenv
    load_dotenv()
except Exception:
    pass  # .env support is optional

try:
    import speech_recognition as sr
    HAS_SR = True
except Exception:
    sr = None
    HAS_SR = False

try:
    import pyttsx3
    HAS_TTS = True
except Exception:
    pyttsx3 = None
    HAS_TTS = False

try:
    import wikipedia
    HAS_WIKI = True
except Exception:
    wikipedia = None
    HAS_WIKI = False

try:
    import psutil
    HAS_PSUTIL = True
except Exception:
    psutil = None
    HAS_PSUTIL = False

try:
    import pyautogui
    HAS_PYAUTOGUI = True
except Exception:
    pyautogui = None
    HAS_PYAUTOGUI = False

try:
    import pyjokes
    HAS_JOKES = True
except Exception:
    pyjokes = None
    HAS_JOKES = False

try:
    import pywhatkit
    HAS_PYWHATKIT = True
except Exception:
    pywhatkit = None
    HAS_PYWHATKIT = False

try:
    import wolframalpha
    HAS_WOLFRAM = True
except Exception:
    wolframalpha = None
    HAS_WOLFRAM = False

try:
    import google.generativeai as genai
    HAS_GEMINI = True
except Exception:
    genai = None
    HAS_GEMINI = False

try:
    import spotipy
    from spotipy.oauth2 import SpotifyOAuth
    HAS_SPOTIFY = True
except Exception:
    spotipy = None
    HAS_SPOTIFY = False

try:
    import pyperclip
    HAS_CLIPBOARD = True
except Exception:
    pyperclip = None
    HAS_CLIPBOARD = False

try:
    from google.oauth2.credentials import Credentials  # noqa: F401
    from google_auth_oauthlib.flow import InstalledAppFlow
    from google.auth.transport.requests import Request
    from googleapiclient.discovery import build
    HAS_GCAL = True
except Exception:
    HAS_GCAL = False


# ================= CONFIGURATION =================
IS_WINDOWS = platform.system() == "Windows"
IS_MAC = platform.system() == "Darwin"
IS_LINUX = platform.system() == "Linux"

# Store per-user data in a sensible location on every OS.
if IS_WINDOWS and os.environ.get("APPDATA"):
    CONFIG_DIR = os.path.join(os.environ["APPDATA"], "Jarvis")
else:
    CONFIG_DIR = os.path.join(os.path.expanduser("~"), ".jarvis")
os.makedirs(CONFIG_DIR, exist_ok=True)

CONFIG_FILE = os.path.join(CONFIG_DIR, "config.json")
TODO_FILE = os.path.join(CONFIG_DIR, "todos.json")
REMINDER_FILE = os.path.join(CONFIG_DIR, "reminders.json")

DEFAULT_CONFIG = {
    "assistant_name": "Jarvis",
    "user_title": "Sir",
    "voice_rate": 180,
    "apps": {
        "youtube": "https://www.youtube.com",
        "github": "https://www.github.com",
        "google": "https://www.google.com",
        "gmail": "https://mail.google.com",
    },
}


def load_config():
    if os.path.exists(CONFIG_FILE):
        try:
            with open(CONFIG_FILE, "r") as f:
                data = json.load(f)
            # merge defaults so new keys appear for old configs
            merged = dict(DEFAULT_CONFIG)
            merged.update(data)
            merged["apps"] = {**DEFAULT_CONFIG["apps"], **data.get("apps", {})}
            return merged
        except Exception:
            pass
    return dict(DEFAULT_CONFIG)


def save_config(cfg):
    try:
        with open(CONFIG_FILE, "w") as f:
            json.dump(cfg, f, indent=4)
    except Exception as e:
        print(f"Could not save config: {e}")


config = load_config()
ASSISTANT_NAME = config.get("assistant_name", "Jarvis")
USER_TITLE = config.get("user_title", "Sir")


def env(key, default=""):
    return os.environ.get(key, default)


# ---- Secrets / API keys (all optional, read from environment / .env) ----
GEMINI_API_KEY = env("GEMINI_API_KEY")
GEMINI_MODEL = env("GEMINI_MODEL", "gemini-1.5-flash")
# Groq (fast open-model inference via an OpenAI-compatible API). No SDK needed.
GROQ_API_KEY = env("GROQ_API_KEY")
GROQ_MODEL = env("GROQ_MODEL", "llama-3.3-70b-versatile")
# Which brain to use when both are set: "groq", "gemini", or "auto" (Groq first).
AI_PROVIDER = env("AI_PROVIDER", "auto").lower()
WEATHER_API_KEY = env("OPENWEATHER_API_KEY")
WOLFRAM_APP_ID = env("WOLFRAM_APP_ID")
EMAIL_SENDER = env("EMAIL_SENDER")
EMAIL_PASSWORD = env("EMAIL_PASSWORD")
DEFAULT_CITY = env("DEFAULT_CITY", "")
SPOTIFY_CLIENT_ID = env("SPOTIFY_CLIENT_ID")
SPOTIFY_CLIENT_SECRET = env("SPOTIFY_CLIENT_SECRET")
SPOTIFY_REDIRECT_URI = env("SPOTIFY_REDIRECT_URI", "http://localhost:8888/callback")

# --------------------------------------------------------------------------
# Output plumbing. speak() normally prints + speaks aloud. When the web layer
# (or a test) is capturing a single command, spoken lines are collected into a
# thread-local buffer and returned instead. Proactive messages (reminders,
# alarms) go onto a shared event queue that the web UI can poll.
# --------------------------------------------------------------------------
import collections  # noqa: E402

_capture = threading.local()
_event_queue = collections.deque(maxlen=50)
_event_lock = threading.Lock()


def push_event(text):
    """Queue a proactive message (reminder/alarm) for the web UI to pick up."""
    with _event_lock:
        _event_queue.append({
            "text": text,
            "time": datetime.datetime.now().strftime("%H:%M:%S"),
        })


def drain_events():
    with _event_lock:
        items = list(_event_queue)
        _event_queue.clear()
    return items

# ================= SPEECH ENGINE (lazy) =================
_engine = None
_engine_lock = threading.Lock()


def _get_engine():
    global _engine
    if not HAS_TTS:
        return None
    with _engine_lock:
        if _engine is None:
            try:
                _engine = pyttsx3.init("sapi5") if IS_WINDOWS else pyttsx3.init()
                voices = _engine.getProperty("voices")
                if voices:
                    _engine.setProperty("voice", voices[0].id)
                _engine.setProperty("rate", config.get("voice_rate", 180))
            except Exception as e:
                print(f"TTS init failed: {e}")
                _engine = None
    return _engine


def speak(text):
    """Say something out loud, print it, and/or capture it for the web layer."""
    print(f"{ASSISTANT_NAME.upper()}: {text}")
    buf = getattr(_capture, "buffer", None)
    if buf is not None:
        # We're servicing a captured command (web/test): collect, don't speak.
        buf.append(text)
        return
    engine = _get_engine()
    if engine is not None:
        try:
            engine.say(text)
            engine.runAndWait()
        except Exception as e:
            print(f"(speech error: {e})")


# ================= AI BRAIN (multi-provider, lazy, with memory) =================
# Two interchangeable backends: Groq (fast open models via an OpenAI-compatible
# REST API — needs only `requests`) and Google Gemini. Both keep conversation
# memory. ask_ai() picks a provider from what's configured + AI_PROVIDER.

def _system_prompt():
    return (
        f"You are {ASSISTANT_NAME}, a concise, helpful voice assistant "
        f"inspired by Iron Man's AI. Address the user as '{USER_TITLE}'. "
        "Keep answers short and speakable unless asked for detail."
    )


def has_groq():
    return bool(GROQ_API_KEY) and requests is not None


def has_gemini():
    return HAS_GEMINI and bool(GEMINI_API_KEY)


def active_ai_provider():
    """Resolve which brain to use given config + AI_PROVIDER preference."""
    if AI_PROVIDER == "groq":
        return "groq" if has_groq() else None
    if AI_PROVIDER == "gemini":
        return "gemini" if has_gemini() else None
    # auto: prefer Groq (faster), fall back to Gemini
    if has_groq():
        return "groq"
    if has_gemini():
        return "gemini"
    return None


# ---- Groq ----
_groq_history = []  # OpenAI-style [{"role","content"}, ...]


def _ask_groq(prompt):
    _groq_history.append({"role": "user", "content": prompt})
    try:
        resp = requests.post(
            "https://api.groq.com/openai/v1/chat/completions",
            headers={"Authorization": f"Bearer {GROQ_API_KEY}",
                     "Content-Type": "application/json"},
            json={
                "model": GROQ_MODEL,
                "messages": [{"role": "system", "content": _system_prompt()}]
                            + _groq_history[-12:],  # keep recent context
                "temperature": 0.6,
                "max_tokens": 600,
            },
            timeout=30,
        )
        data = resp.json()
        if resp.status_code != 200:
            _groq_history.pop()  # drop the failed turn
            print(f"Groq error {resp.status_code}: {data}")
            return None
        text = data["choices"][0]["message"]["content"].strip()
        _groq_history.append({"role": "assistant", "content": text})
        return text
    except Exception as e:
        if _groq_history:
            _groq_history.pop()
        print(f"Groq error: {e}")
        return None


# ---- Gemini ----
_gemini_model = None
_chat_session = None


def _get_chat():
    """Return a Gemini chat session that keeps conversation history, or None."""
    global _gemini_model, _chat_session
    if not has_gemini():
        return None
    if _chat_session is None:
        try:
            genai.configure(api_key=GEMINI_API_KEY)
            try:
                _gemini_model = genai.GenerativeModel(
                    GEMINI_MODEL, system_instruction=_system_prompt()
                )
            except TypeError:
                # Older SDKs don't support system_instruction.
                _gemini_model = genai.GenerativeModel(GEMINI_MODEL)
            _chat_session = _gemini_model.start_chat(history=[])
        except Exception as e:
            print(f"Gemini init failed: {e}")
            return None
    return _chat_session


def _ask_gemini(prompt):
    chat = _get_chat()
    if chat is None:
        return None
    try:
        resp = chat.send_message(prompt)
        return (resp.text or "").strip()
    except Exception as e:
        print(f"Gemini error: {e}")
        return None


def ask_ai(prompt):
    """Ask the active AI brain, remembering context. Returns text or None."""
    provider = active_ai_provider()
    if provider == "groq":
        return _ask_groq(prompt)
    if provider == "gemini":
        return _ask_gemini(prompt)
    return None


# ================= INPUT (voice or text) =================
class Listener:
    def __init__(self, mode="auto"):
        self.mode = mode
        if mode == "auto":
            self.voice = HAS_SR and self._mic_available()
        elif mode == "voice":
            self.voice = HAS_SR
        else:
            self.voice = False

    @staticmethod
    def _mic_available():
        if not HAS_SR:
            return False
        try:
            return len(sr.Microphone.list_microphone_names()) > 0
        except Exception:
            return False

    def listen(self):
        if self.voice:
            return self._listen_voice()
        return self._listen_text()

    def _listen_text(self):
        try:
            return input("You> ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            return "exit"

    def _listen_voice(self):
        r = sr.Recognizer()
        try:
            with sr.Microphone() as source:
                print("Listening...")
                r.pause_threshold = 1
                r.adjust_for_ambient_noise(source, duration=1)
                audio = r.listen(source, timeout=6, phrase_time_limit=8)
            print("Recognizing...")
            query = r.recognize_google(audio, language="en-in")
            print(f"You said: {query}")
            return query.lower()
        except sr.WaitTimeoutError:
            return ""
        except sr.UnknownValueError:
            return ""
        except Exception as e:
            print(f"Listen error: {e}")
            return ""


# ================= GREETING =================
def wish_me():
    hour = datetime.datetime.now().hour
    if hour < 12:
        greeting = "Good Morning"
    elif hour < 18:
        greeting = "Good Afternoon"
    else:
        greeting = "Good Evening"
    speak(f"{greeting} {USER_TITLE}. I am {ASSISTANT_NAME}. How may I assist you today?")


# ================= APPLICATION / WEB CONTROL =================
def open_target(name):
    """Open a configured app/site, a known site, or a bare URL/domain."""
    name = name.strip()
    key = name.lower()

    if key in config["apps"]:
        target = config["apps"][key]
        if isinstance(target, str) and target.startswith("http"):
            webbrowser.open(target)
        else:
            _open_local_app(target, key)
        speak(f"Opening {key}")
        return

    # Looks like a URL / domain
    if "." in key and " " not in key:
        url = key if key.startswith("http") else f"https://{key}"
        webbrowser.open(url)
        speak(f"Opening {name}")
        return

    # Try to launch as a local application name
    if _open_local_app(name, key):
        speak(f"Opening {name}")
        return

    # Fall back to a web search
    webbrowser.open(f"https://www.google.com/search?q={name}")
    speak(f"I couldn't find an app called {name}, so I searched the web for it.")


def _open_local_app(target, key):
    paths = target if isinstance(target, list) else [target]
    for path in paths:
        try:
            expanded = os.path.expandvars(os.path.expanduser(path))
            if IS_WINDOWS:
                os.startfile(expanded)  # noqa: works on Windows only
                return True
            elif IS_MAC:
                os.system(f'open -a "{expanded}" 2>/dev/null')
                return True
            else:
                os.system(f'{expanded} >/dev/null 2>&1 &')
                return True
        except Exception:
            continue
    return False


# ================= SYSTEM COMMANDS (cross-platform) =================
def system_command(command):
    try:
        if "shutdown" in command:
            speak("Shutting down the system")
            os.system("shutdown /s /t 1" if IS_WINDOWS else "shutdown -h now")
        elif "restart" in command:
            speak("Restarting the system")
            os.system("shutdown /r /t 1" if IS_WINDOWS else "shutdown -r now")
        elif "sleep" in command:
            speak("Putting the system to sleep")
            if IS_WINDOWS:
                os.system("rundll32.exe powrprof.dll,SetSuspendState 0,1,0")
            elif IS_MAC:
                os.system("pmset sleepnow")
            else:
                os.system("systemctl suspend")
        elif "lock" in command:
            speak("Locking the system")
            if IS_WINDOWS:
                os.system("rundll32.exe user32.dll,LockWorkStation")
            elif IS_MAC:
                os.system("pmset displaysleepnow")
            else:
                os.system("loginctl lock-session 2>/dev/null || xdg-screensaver lock")
    except Exception as e:
        speak("Sorry, I couldn't execute that system command.")
        print(e)


def system_stats():
    if not HAS_PSUTIL:
        speak("System statistics need the psutil library, which isn't installed.")
        return
    try:
        cpu = psutil.cpu_percent(interval=0.5)
        mem = psutil.virtual_memory()
        disk = psutil.disk_usage(os.path.abspath(os.sep))
        parts = [
            f"CPU is at {cpu} percent",
            f"memory at {mem.percent} percent",
            f"disk at {disk.percent} percent",
        ]
        battery = getattr(psutil, "sensors_battery", lambda: None)()
        if battery is not None:
            plugged = "charging" if battery.power_plugged else "on battery"
            parts.append(f"battery at {int(battery.percent)} percent and {plugged}")
        speak(". ".join(parts))
    except Exception as e:
        speak("I couldn't read the system statistics.")
        print(e)


def volume_control(command):
    """Media-key based volume control (requires pyautogui)."""
    if not HAS_PYAUTOGUI:
        speak("Volume control needs the pyautogui library, which isn't installed.")
        return
    try:
        if "mute" in command:
            pyautogui.press("volumemute")
            speak("Toggled mute")
        elif "up" in command or "increase" in command:
            for _ in range(5):
                pyautogui.press("volumeup")
            speak("Volume up")
        elif "down" in command or "decrease" in command or "lower" in command:
            for _ in range(5):
                pyautogui.press("volumedown")
            speak("Volume down")
    except Exception as e:
        speak("I couldn't change the volume.")
        print(e)


# ================= INFORMATION =================
def get_time():
    speak(f"{USER_TITLE}, the time is {datetime.datetime.now().strftime('%I:%M %p')}")


def get_date():
    speak(f"Today is {datetime.datetime.now().strftime('%A, %B %d, %Y')}")


def wiki_search(query):
    if not HAS_WIKI:
        speak("Wikipedia support isn't installed. Let me use my AI knowledge instead.")
        answer = ask_ai(query)
        speak(answer or "I couldn't find that information.")
        return
    try:
        query = query.replace("wikipedia", "").strip()
        speak("Searching Wikipedia...")
        result = wikipedia.summary(query, sentences=2)
        speak("According to Wikipedia,")
        speak(result)
    except Exception:
        answer = ask_ai(query)
        speak(answer or "I couldn't find that on Wikipedia.")


def define_word(word):
    """Free dictionary lookup via dictionaryapi.dev."""
    if requests is None:
        speak("I need the requests library to look up definitions.")
        return
    word = word.strip()
    try:
        url = f"https://api.dictionaryapi.dev/api/v2/entries/en/{word}"
        data = requests.get(url, timeout=10).json()
        meaning = data[0]["meanings"][0]
        pos = meaning["partOfSpeech"]
        definition = meaning["definitions"][0]["definition"]
        speak(f"{word}, {pos}: {definition}")
    except Exception:
        speak(f"I couldn't find a definition for {word}.")


def get_weather(city):
    if not WEATHER_API_KEY:
        speak("Weather needs an OpenWeatherMap API key set in your .env file.")
        return
    if requests is None:
        speak("I need the requests library for weather.")
        return
    try:
        url = (
            "https://api.openweathermap.org/data/2.5/weather"
            f"?q={city}&appid={WEATHER_API_KEY}&units=metric"
        )
        r = requests.get(url, timeout=10).json()
        if r.get("cod") != 200:
            speak(f"I couldn't find weather for {city}.")
            return
        temp = r["main"]["temp"]
        desc = r["weather"][0]["description"]
        humidity = r["main"]["humidity"]
        wind = r["wind"]["speed"]
        speak(
            f"Weather in {city}: {desc}. Temperature {temp} degrees Celsius, "
            f"humidity {humidity} percent, wind {wind} meters per second."
        )
    except Exception as e:
        speak("I couldn't fetch the weather.")
        print(e)


def get_news(num=5):
    """Fetch headlines. Uses GNews API key if present, else Gemini."""
    api_key = env("GNEWS_API_KEY")
    if api_key and requests is not None:
        try:
            url = (
                "https://gnews.io/api/v4/top-headlines"
                f"?lang=en&max={num}&apikey={api_key}"
            )
            articles = requests.get(url, timeout=10).json().get("articles", [])
            if articles:
                speak("Here are the latest headlines:")
                for i, a in enumerate(articles[:num], 1):
                    speak(f"{i}. {a['title']}")
                return
        except Exception as e:
            print(f"News error: {e}")
    answer = ask_ai("Give me a short list of today's top news headlines.")
    speak(answer or "I couldn't fetch the news right now.")


def public_ip():
    if requests is None:
        speak("I need the requests library to check your IP address.")
        return
    try:
        ip = requests.get("https://api.ipify.org", timeout=10).text
        speak(f"Your public IP address is {ip}")
    except Exception:
        speak("I couldn't determine your public IP address.")


def convert_currency(amount, base, target):
    if requests is None:
        speak("I need the requests library for currency conversion.")
        return
    try:
        base, target = base.upper(), target.upper()
        url = f"https://open.er-api.com/v6/latest/{base}"
        rates = requests.get(url, timeout=10).json().get("rates", {})
        if target not in rates:
            speak(f"I don't have a rate for {target}.")
            return
        result = round(amount * rates[target], 2)
        speak(f"{amount} {base} is about {result} {target}")
    except Exception:
        speak("I couldn't convert that currency.")


# ================= UTILITIES =================
def tell_joke():
    if HAS_JOKES:
        speak(pyjokes.get_joke())
    else:
        speak(ask_ai("Tell me a short, clean programming joke.") or "Why did the developer go broke? He used up all his cache.")


def calculate(expression):
    # Prefer Wolfram if configured, otherwise safe local math, otherwise AI.
    if HAS_WOLFRAM and WOLFRAM_APP_ID:
        try:
            client = wolframalpha.Client(WOLFRAM_APP_ID)
            res = client.query(expression)
            speak(f"The answer is {next(res.results).text}")
            return
        except Exception:
            pass
    local = _safe_math(expression)
    if local is not None:
        speak(f"The answer is {local}")
        return
    answer = ask_ai(f"Compute or explain: {expression}")
    speak(answer or "I couldn't calculate that.")


def _safe_math(expression):
    """Evaluate a plain arithmetic expression safely, or return None."""
    words = {
        "plus": "+", "add": "+", "minus": "-", "subtract": "-",
        "times": "*", "multiplied by": "*", "into": "*",
        "divided by": "/", "over": "/", "power": "**", "mod": "%",
    }
    expr = expression.lower()
    for w, sym in words.items():
        expr = expr.replace(w, sym)
    expr = "".join(c for c in expr if c in "0123456789+-*/%.() ")
    expr = expr.strip()
    if not expr or not any(c.isdigit() for c in expr):
        return None
    try:
        return eval(expr, {"__builtins__": {}}, {})  # sandboxed: only arithmetic
    except Exception:
        return None


def flip_coin():
    speak(random.choice(["Heads", "Tails"]))


def roll_dice(sides=6):
    speak(f"You rolled a {random.randint(1, sides)}")


def random_number(lo=1, hi=100):
    speak(f"Your random number is {random.randint(lo, hi)}")


def generate_password(length=16):
    chars = string.ascii_letters + string.digits + "!@#$%^&*"
    pwd = "".join(secrets.choice(chars) for _ in range(length))
    if getattr(_capture, "buffer", None) is not None:
        # In the HUD: show it on the page (which does not read it aloud).
        _capture.buffer.append(f"Here is your {length} character password: {pwd}")
        return
    print(f"Generated password: {pwd}")
    speak(f"I've generated a {length} character password and printed it to the screen.")


def take_screenshot():
    if not HAS_PYAUTOGUI:
        speak("Screenshots need the pyautogui library.")
        return
    try:
        ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
        path = os.path.join(CONFIG_DIR, f"screenshot_{ts}.png")
        pyautogui.screenshot(path)
        speak("Screenshot saved.")
        print(f"Saved to {path}")
    except Exception as e:
        speak("I couldn't take a screenshot.")
        print(e)


# ================= NOTES / TO-DO / REMINDERS (persistent) =================
def note(text):
    date = datetime.datetime.now()
    path = os.path.join(CONFIG_DIR, f"note_{date.strftime('%d-%m-%Y')}.txt")
    with open(path, "a") as f:
        f.write(f"{date.strftime('%H:%M:%S')}: {text}\n")
    speak("Note added.")


def _load_json(path, default):
    if os.path.exists(path):
        try:
            with open(path) as f:
                return json.load(f)
        except Exception:
            pass
    return default


def _save_json(path, data):
    with open(path, "w") as f:
        json.dump(data, f, indent=2)


def todo_add(item):
    todos = _load_json(TODO_FILE, [])
    todos.append({"task": item, "done": False,
                  "added": datetime.datetime.now().isoformat(timespec="seconds")})
    _save_json(TODO_FILE, todos)
    speak(f"Added to your to-do list: {item}")


def todo_list():
    todos = _load_json(TODO_FILE, [])
    if not todos:
        speak("Your to-do list is empty.")
        return
    pending = [t for t in todos if not t["done"]]
    if not pending:
        speak("You've completed everything on your list. Well done.")
        return
    speak(f"You have {len(pending)} pending tasks:")
    for i, t in enumerate(pending, 1):
        speak(f"{i}. {t['task']}")


def todo_done(index):
    todos = _load_json(TODO_FILE, [])
    pending = [t for t in todos if not t["done"]]
    if 1 <= index <= len(pending):
        pending[index - 1]["done"] = True
        _save_json(TODO_FILE, todos)
        speak(f"Marked '{pending[index - 1]['task']}' as done.")
    else:
        speak("That task number doesn't exist.")


def notify(text):
    """Proactive announcement: speak it AND queue it for the web UI."""
    push_event(text)
    speak(text)


def add_reminder(text, minutes):
    """Persistent reminder. A background thread fires it (and survives within run)."""
    fire_at = datetime.datetime.now() + datetime.timedelta(minutes=minutes)
    reminders = _load_json(REMINDER_FILE, [])
    reminders.append({"text": text, "fire_at": fire_at.isoformat()})
    _save_json(REMINDER_FILE, reminders)
    speak(f"I'll remind you to {text} in {minutes} minutes.")


def _reminder_worker():
    """Background loop that fires due reminders roughly every 15 seconds."""
    while True:
        try:
            reminders = _load_json(REMINDER_FILE, [])
            if reminders:
                now = datetime.datetime.now()
                remaining = []
                for r in reminders:
                    try:
                        due = datetime.datetime.fromisoformat(r["fire_at"])
                    except Exception:
                        continue
                    if due <= now:
                        notify(f"Reminder, {USER_TITLE}: {r['text']}")
                    else:
                        remaining.append(r)
                if len(remaining) != len(reminders):
                    _save_json(REMINDER_FILE, remaining)
        except Exception as e:
            print(f"Reminder worker error: {e}")
        time.sleep(15)


def set_timer(seconds):
    def _timer():
        time.sleep(seconds)
        notify(f"{USER_TITLE}, your {seconds} second timer is up.")
    threading.Thread(target=_timer, daemon=True).start()
    speak(f"Timer set for {seconds} seconds.")


def set_alarm(when_text):
    """Set an alarm for a clock time like '7:30 am' or '18:45'."""
    now = datetime.datetime.now()
    target = None
    for fmt in ("%I:%M %p", "%I %p", "%H:%M", "%I:%M%p"):
        try:
            t = datetime.datetime.strptime(when_text.strip().upper(), fmt)
            target = now.replace(hour=t.hour, minute=t.minute, second=0, microsecond=0)
            break
        except ValueError:
            continue
    if target is None:
        speak("Try something like: set an alarm for 7:30 am.")
        return
    if target <= now:
        target += datetime.timedelta(days=1)  # next day
    delay = (target - now).total_seconds()

    def _alarm():
        time.sleep(delay)
        notify(f"{USER_TITLE}, this is your alarm for {target.strftime('%I:%M %p')}.")
    threading.Thread(target=_alarm, daemon=True).start()
    speak(f"Alarm set for {target.strftime('%I:%M %p')}.")


# ================= MEDIA =================
def play_on_youtube(song):
    if HAS_PYWHATKIT:
        try:
            speak(f"Playing {song} on YouTube")
            pywhatkit.playonyt(song)
            return
        except Exception as e:
            print(f"YouTube error: {e}")
    webbrowser.open(f"https://www.youtube.com/results?search_query={song}")
    speak(f"Here are YouTube results for {song}.")


# ================= SPOTIFY (lazy) =================
_spotify = None


def _get_spotify():
    global _spotify
    if not (HAS_SPOTIFY and SPOTIFY_CLIENT_ID and SPOTIFY_CLIENT_SECRET):
        return None
    if _spotify is None:
        try:
            _spotify = spotipy.Spotify(auth_manager=SpotifyOAuth(
                client_id=SPOTIFY_CLIENT_ID,
                client_secret=SPOTIFY_CLIENT_SECRET,
                redirect_uri=SPOTIFY_REDIRECT_URI,
                scope="user-read-playback-state,user-modify-playback-state",
                cache_path=os.path.join(CONFIG_DIR, ".spotify_cache")))
        except Exception as e:
            print(f"Spotify init failed: {e}")
            return None
    return _spotify


def play_on_spotify(song):
    sp = _get_spotify()
    if sp is None:
        speak("Spotify isn't configured. Set your Spotify keys in .env, "
              "or I can play it on YouTube instead.")
        play_on_youtube(song)
        return
    try:
        results = sp.search(q=song, limit=1)
        items = results["tracks"]["items"]
        if not items:
            speak(f"I couldn't find {song} on Spotify.")
            return
        sp.start_playback(uris=[items[0]["uri"]])
        speak(f"Playing {song} on Spotify.")
    except Exception as e:
        speak("I couldn't play that on Spotify. Make sure Spotify is open and active.")
        print(f"Spotify error: {e}")


# ================= EMAIL =================
def send_email(recipient, subject, body):
    if not (EMAIL_SENDER and EMAIL_PASSWORD):
        speak("Email isn't configured. Add EMAIL_SENDER and EMAIL_PASSWORD to your .env "
              "(use a Google App Password).")
        return
    try:
        import smtplib
        from email.mime.text import MIMEText
        from email.mime.multipart import MIMEMultipart
        msg = MIMEMultipart()
        msg["From"] = EMAIL_SENDER
        msg["To"] = recipient
        msg["Subject"] = subject
        msg.attach(MIMEText(body, "plain"))
        server = smtplib.SMTP("smtp.gmail.com", 587)
        server.starttls()
        server.login(EMAIL_SENDER, EMAIL_PASSWORD)
        server.send_message(msg)
        server.quit()
        speak("Email sent successfully.")
    except Exception as e:
        speak("I couldn't send the email.")
        print(f"Email error: {e}")


# ================= WHATSAPP =================
def send_whatsapp(number, message):
    if not HAS_PYWHATKIT:
        speak("WhatsApp messaging needs the pywhatkit library.")
        return
    try:
        speak(f"Opening WhatsApp to message {number}.")
        # Sends via WhatsApp Web; opens a browser tab.
        pywhatkit.sendwhatmsg_instantly(number, message, wait_time=15, tab_close=True)
        speak("Message queued in WhatsApp Web.")
    except Exception as e:
        speak("I couldn't send the WhatsApp message.")
        print(f"WhatsApp error: {e}")


# ================= GOOGLE CALENDAR (lazy) =================
_calendar_service = None


def _get_calendar():
    """Lazily authenticate Google Calendar. Never crashes on startup."""
    global _calendar_service
    if not HAS_GCAL:
        return None
    if _calendar_service is not None:
        return _calendar_service
    creds = None
    token_path = os.path.join(CONFIG_DIR, "token.pickle")
    creds_path = os.path.join(CONFIG_DIR, "credentials.json")
    scopes = ["https://www.googleapis.com/auth/calendar"]
    try:
        import pickle
        if os.path.exists(token_path):
            with open(token_path, "rb") as t:
                creds = pickle.load(t)
        if not creds or not creds.valid:
            if creds and creds.expired and creds.refresh_token:
                creds.refresh(Request())
            elif os.path.exists(creds_path):
                flow = InstalledAppFlow.from_client_secrets_file(creds_path, scopes)
                creds = flow.run_local_server(port=0)
            else:
                return None  # no credentials.json yet
            with open(token_path, "wb") as t:
                pickle.dump(creds, t)
        _calendar_service = build("calendar", "v3", credentials=creds)
        return _calendar_service
    except Exception as e:
        print(f"Calendar auth failed: {e}")
        return None


def calendar_events(num=5):
    svc = _get_calendar()
    if svc is None:
        speak("Google Calendar isn't set up. Place your credentials.json in "
              f"{CONFIG_DIR} and try again.")
        return
    try:
        now = datetime.datetime.utcnow().isoformat() + "Z"
        result = svc.events().list(calendarId="primary", timeMin=now, maxResults=num,
                                   singleEvents=True, orderBy="startTime").execute()
        events = result.get("items", [])
        if not events:
            speak("You have no upcoming events.")
            return
        speak(f"You have {len(events)} upcoming events:")
        for e in events:
            start = e["start"].get("dateTime", e["start"].get("date"))
            speak(f"{e.get('summary', 'Untitled')} at {start}")
    except Exception as e:
        speak("I couldn't read your calendar.")
        print(f"Calendar error: {e}")


def add_calendar_event(summary, start_iso, minutes=60):
    svc = _get_calendar()
    if svc is None:
        speak("Google Calendar isn't set up.")
        return
    try:
        end = (datetime.datetime.fromisoformat(start_iso)
               + datetime.timedelta(minutes=minutes)).isoformat()
        svc.events().insert(calendarId="primary", body={
            "summary": summary,
            "start": {"dateTime": start_iso, "timeZone": "UTC"},
            "end": {"dateTime": end, "timeZone": "UTC"},
        }).execute()
        speak(f"Added '{summary}' to your calendar.")
    except Exception as e:
        speak("I couldn't add that event.")
        print(f"Calendar error: {e}")


# ================= TRANSLATE / CLIPBOARD =================
def translate(text, target_language):
    """Translate via Gemini (no extra dependency needed)."""
    answer = ask_ai(
        f"Translate the following text into {target_language}. "
        f"Reply with ONLY the translation, nothing else:\n\n{text}"
    )
    if answer:
        speak(answer)
    else:
        speak("Translation needs an AI brain (Groq or Gemini) configured in your .env.")


def clipboard_copy(text):
    if not HAS_CLIPBOARD:
        speak("Clipboard access needs the pyperclip library.")
        return
    try:
        pyperclip.copy(text)
        speak("Copied to your clipboard.")
    except Exception:
        speak("I couldn't access the clipboard.")


def clipboard_read():
    if not HAS_CLIPBOARD:
        speak("Clipboard access needs the pyperclip library.")
        return
    try:
        content = pyperclip.paste()
        speak(f"Your clipboard says: {content}" if content else "Your clipboard is empty.")
    except Exception:
        speak("I couldn't access the clipboard.")


# ================= DAILY BRIEFING =================
def briefing():
    """A quick 'good morning' rundown: time, weather, agenda, tasks, headlines."""
    hour = datetime.datetime.now().hour
    part = "morning" if hour < 12 else "afternoon" if hour < 18 else "evening"
    speak(f"Good {part}, {USER_TITLE}. Here is your briefing.")
    speak(f"It is {datetime.datetime.now().strftime('%A, %B %d, %I:%M %p')}.")
    if DEFAULT_CITY and WEATHER_API_KEY:
        get_weather(DEFAULT_CITY)
    todos = _load_json(TODO_FILE, [])
    pending = [t for t in todos if not t["done"]]
    if pending:
        speak(f"You have {len(pending)} pending tasks. "
              f"The first is: {pending[0]['task']}.")
    if HAS_GCAL:
        calendar_events(3)
    get_news(3)
    speak("That's your briefing. Have a productive day.")


# ================= HELP =================
def show_help():
    # A compact, grouped overview — spoken and shown in the web HUD.
    speak(f"Here are some things you can ask me, {USER_TITLE}:")
    speak("Info: time, date, weather in a city, news, define a word, or wikipedia a topic.")
    speak("Productivity: todo add and todo list, remind me, set a timer or an alarm, take a note.")
    speak("System: system stats, volume up or down, lock, sleep, screenshot.")
    speak("Media and more: play a song, translate text, convert currency, my calendar, send email.")
    speak("Fun: joke, flip a coin, roll a dice, generate a password. Or just ask me anything.")
    # Full reference table to the console for desktop users.
    lines = [
        "open <app or website>            - launch an app or site",
        "what is / who is / search <x>    - ask me anything",
        "time / date                      - current time or date",
        "weather in <city>                - current weather",
        "news                             - today's headlines",
        "define <word>                    - dictionary definition",
        "calculate <expression>           - do math",
        "convert 10 usd to eur            - currency conversion",
        "todo add <task> / todo list      - manage your to-do list",
        "remind me to <x> in <n> minutes  - set a reminder",
        "set timer for <n> seconds        - quick timer",
        "system stats                     - CPU / memory / battery",
        "volume up / down / mute          - control volume",
        "play <song> [on spotify]         - play music",
        "briefing / good morning          - time, weather, agenda, news",
        "set an alarm for 7:30 am         - alarm at a clock time",
        "translate <text> to <language>   - translate anything",
        "my calendar / upcoming events    - Google Calendar agenda",
        "send email / send a whatsapp     - messaging",
        "copy <text> to clipboard         - clipboard control",
        "take a note <text>               - save a note",
        "screenshot                       - capture the screen",
        "joke / flip a coin / roll a dice - fun",
        "generate a password              - random strong password",
        "my ip                            - your public IP address",
        "lock / sleep / shutdown / restart- system control",
        "exit / quit / goodbye            - shut me down",
    ]
    print("\n".join("  " + l for l in lines))


# ================= COMMAND ROUTER =================
WAKE_WORDS = ("jarvis", "hey jarvis", "okay jarvis")


def _extract_number(text, default=None):
    for token in text.replace(":", " ").split():
        if token.isdigit():
            return int(token)
    return default


def handle(query, listener):
    """Route a single command. Returns False to exit, True otherwise."""
    if not query:
        return True

    # Strip wake word if present (voice mode nicety).
    for w in WAKE_WORDS:
        if query.startswith(w):
            query = query[len(w):].strip()
            break
    if not query:
        return True

    q = query
    tokens = q.split()

    # ---- exit ----
    if any(w in q for w in ("exit", "quit", "goodbye", "good bye", "shut down jarvis", "stop listening")):
        speak(f"Goodbye {USER_TITLE}. Have a great day!")
        return False

    # ---- help ----
    if q in ("help", "what can you do", "commands"):
        show_help()
        return True

    # ---- open ----
    if q.startswith("open "):
        open_target(q[5:])
        return True

    # ---- time / date ---- (word-based so "15 times 12" isn't caught)
    if ("time" in tokens or "what time" in q or "the time" in q) and "timer" not in q:
        get_time(); return True
    if "date" in tokens or "day is it" in q or q == "today":
        get_date(); return True

    # ---- system control ----
    if any(w in q for w in ("shutdown", "shut down", "restart", "lock the", "put to sleep")) or q in ("lock", "sleep"):
        system_command(q); return True
    if "system stat" in q or "system info" in q or "cpu" in q or ("battery" in q):
        system_stats(); return True
    if "volume" in q or "mute" in q:
        volume_control(q); return True

    # ---- notes / todo / reminders / timer ----
    if q.startswith("take a note") or q.startswith("note ") or q.startswith("remember "):
        text = q.replace("take a note", "").replace("note", "", 1).replace("remember", "", 1).strip()
        if not text:
            speak("What should I note down?")
            text = listener.listen()
        if text:
            note(text)
        return True
    if q.startswith("todo add") or q.startswith("add task") or q.startswith("add to do"):
        item = q.replace("todo add", "").replace("add task", "").replace("add to do", "").strip()
        if item:
            todo_add(item)
        else:
            speak("What task should I add?")
            item = listener.listen()
            if item:
                todo_add(item)
        return True
    if "todo list" in q or "to do list" in q or "my tasks" in q or "show tasks" in q:
        todo_list(); return True
    if q.startswith("complete task") or q.startswith("done task") or q.startswith("finish task"):
        idx = _extract_number(q, 1)
        todo_done(idx); return True
    if q.startswith("remind me"):
        try:
            body = q.split("to", 1)[1] if "to" in q else q
            if " in " in body:
                text, after = body.rsplit(" in ", 1)  # rsplit avoids "drink"/"in" clash
                minutes = _extract_number(after, 5)
            else:
                text, minutes = body, 5
            add_reminder(text.strip(), minutes)
        except Exception:
            speak("Try: remind me to call mom in 30 minutes.")
        return True
    if "set timer" in q or "start timer" in q:
        secs = _extract_number(q, 60)
        if "minute" in q:
            secs *= 60
        set_timer(secs); return True

    # ---- info lookups ----
    if "wikipedia" in q:
        wiki_search(q); return True
    if q.startswith("define ") or q.startswith("definition of ") or q.startswith("meaning of "):
        word = q.replace("definition of", "").replace("define", "").replace("meaning of", "").strip()
        define_word(word); return True
    if "weather" in q:
        city = q.replace("weather", "").replace("in", "").replace("the", "").strip()
        if not city:
            speak("Which city?")
            city = listener.listen()
        if city:
            get_weather(city)
        return True
    if "news" in q or "headlines" in q:
        get_news(); return True
    if "my ip" in q or "ip address" in q:
        public_ip(); return True

    # ---- currency ----
    if "convert" in q and ("to" in q):
        try:
            parts = q.replace("convert", "").strip().split()
            amount = float(parts[0])
            base = parts[1]
            target = parts[parts.index("to") + 1]
            convert_currency(amount, base, target)
            return True
        except Exception:
            speak("Try: convert 10 usd to eur.")
            return True

    # ---- math ----
    if q.startswith("calculate") or q.startswith("what's") or (
        any(op in q for op in ("plus", "minus", "times", "divided by", "multiplied")) and any(c.isdigit() for c in q)
    ):
        calculate(q.replace("calculate", "").replace("what's", "").strip() or q)
        return True

    # ---- media ----
    if q.startswith("play "):
        song = q[5:]
        if "on spotify" in song:
            play_on_spotify(song.replace("on spotify", "").strip())
        else:
            play_on_youtube(song.replace("on youtube", "").strip())
        return True

    # ---- daily briefing ----
    if q in ("briefing", "brief me", "good morning", "morning briefing", "daily briefing"):
        briefing(); return True

    # ---- alarm ----
    if "alarm" in q:
        when = q.split("for", 1)[1].strip() if "for" in q else ""
        set_alarm(when or "")
        return True

    # ---- email ----
    if q.startswith("send email") or q.startswith("send an email") or q.startswith("email "):
        speak("Who should I email?")
        to = listener.listen()
        speak("What's the subject?")
        subject = listener.listen()
        speak("What should the message say?")
        body = listener.listen()
        if to:
            send_email(to, subject or "(no subject)", body or "")
        else:
            speak("I need a recipient to send an email.")
        return True

    # ---- whatsapp ----
    if "whatsapp" in q:
        speak("What's the phone number, including country code?")
        number = listener.listen().replace(" ", "")
        speak("What should the message say?")
        body = listener.listen()
        if number and body:
            send_whatsapp(number, body)
        else:
            speak("I need a number and a message.")
        return True

    # ---- calendar ----
    if "calendar" in q or "upcoming event" in q or "my agenda" in q or "my schedule" in q:
        calendar_events(); return True

    # ---- translate ----
    if q.startswith("translate "):
        rest = q[len("translate "):]
        if " to " in rest:
            text, lang = rest.rsplit(" to ", 1)
            translate(text.strip(), lang.strip())
        else:
            speak("Try: translate good morning to French.")
        return True

    # ---- clipboard ----
    if "read clipboard" in q or "what's on my clipboard" in q or q == "paste":
        clipboard_read(); return True
    if q.startswith("copy ") and "clipboard" in q:
        text = q[5:].replace("to clipboard", "").replace("to the clipboard", "").strip()
        clipboard_copy(text); return True

    # ---- fun / utilities ----
    if "joke" in q:
        tell_joke(); return True
    if "flip a coin" in q or "flip coin" in q or "toss a coin" in q:
        flip_coin(); return True
    if "roll a dice" in q or "roll dice" in q or "roll a die" in q:
        roll_dice(); return True
    if "random number" in q:
        random_number(); return True
    if "generate" in q and "password" in q:
        length = _extract_number(q, 16)
        generate_password(length); return True
    if "screenshot" in q or "screen shot" in q:
        take_screenshot(); return True

    # ---- fall back to conversational AI ----
    answer = ask_ai(query)
    if answer:
        speak(answer)
    elif active_ai_provider() is None:
        speak("I'm not sure how to help with that, and my AI brain isn't configured. "
              "Add a Groq or Gemini key to your .env. Say 'help' to hear what I can do.")
    else:
        speak("I couldn't reach my AI brain just now — please check your connection. "
              "Say 'help' to hear what I can do offline.")
    return True


# ================= PROGRAMMATIC ENTRY (web / tests) =================
class _SilentListener:
    """A listener for one-shot commands (web/tests): follow-up prompts get ''."""
    voice = False

    def listen(self):
        return ""


def process_command(query):
    """Run a single command and return the spoken responses as a list of strings.

    Used by the web server and the test-suite. Does not use audio; instead it
    captures everything speak() would say into a thread-local buffer.
    """
    _capture.buffer = []
    try:
        cont = handle((query or "").strip().lower(), _SilentListener())
        return {"responses": list(_capture.buffer), "keep_open": cont}
    except Exception as e:
        return {"responses": [f"Something went wrong: {e}"], "keep_open": True}
    finally:
        _capture.buffer = None


# ================= MAIN LOOP =================
def run_jarvis(listener, gui=None):
    if gui:
        gui.set_status(f"{ASSISTANT_NAME} is running "
                       f"({'voice' if listener.voice else 'text'} mode)")
    wish_me()
    if not listener.voice:
        print("(Text mode: type your commands. Type 'help' for options, 'exit' to quit.)")
    while True:
        try:
            query = listener.listen()
        except KeyboardInterrupt:
            speak("Goodbye.")
            break
        if gui and query:
            gui.set_status(f"Heard: {query[:40]}")
        if not handle(query, listener):
            break
    if gui:
        gui.close()
    os._exit(0)


# ================= OPTIONAL GUI =================
def start_gui():
    try:
        from tkinter import Tk, Label
    except Exception:
        return None

    class JarvisGUI:
        def __init__(self):
            self.root = Tk()
            self.root.title(ASSISTANT_NAME)
            self.root.geometry("340x140")
            self.root.configure(bg="black")
            self.label = Label(self.root, text=f"{ASSISTANT_NAME} starting...",
                               fg="#00e676", bg="black", font=("Arial", 12), wraplength=320)
            self.label.pack(pady=40, padx=10)

        def set_status(self, text):
            try:
                self.label.config(text=text)
                self.root.update_idletasks()
            except Exception:
                pass

        def close(self):
            try:
                self.root.destroy()
            except Exception:
                pass

    try:
        return JarvisGUI()
    except Exception:
        return None


def print_capabilities():
    provider = active_ai_provider()
    brain = {"groq": f"AI brain: Groq ({GROQ_MODEL})",
             "gemini": f"AI brain: Gemini ({GEMINI_MODEL})"}.get(provider, "AI brain")
    caps = {
        "Speech recognition (mic input)": HAS_SR,
        "Text-to-speech (voice output)": HAS_TTS,
        brain: provider is not None,
        "Wikipedia": HAS_WIKI,
        "System stats (psutil)": HAS_PSUTIL,
        "Screenshots/volume (pyautogui)": HAS_PYAUTOGUI,
        "YouTube playback (pywhatkit)": HAS_PYWHATKIT,
        "Weather (API key)": bool(WEATHER_API_KEY),
    }
    print("=" * 44)
    print(f"  {ASSISTANT_NAME} capability check")
    print("=" * 44)
    for name, ok in caps.items():
        print(f"  [{'x' if ok else ' '}] {name}")
    print("=" * 44)


def run_cli(args):
    """The classic terminal/desktop assistant (voice or text)."""
    print_capabilities()
    mode = "auto"
    if args.text:
        mode = "text"
    elif args.voice:
        mode = "voice"
    listener = Listener(mode=mode)
    threading.Thread(target=_reminder_worker, daemon=True).start()
    gui = None if args.no_gui else start_gui()
    if gui is not None:
        threading.Thread(target=run_jarvis, args=(listener, gui), daemon=True).start()
        gui.root.mainloop()
    else:
        run_jarvis(listener, None)


# ================================================================
#  WEB HUD  —  the Iron Man style interface, embedded in this file
# ================================================================
HUD_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>J.A.R.V.I.S.</title>
<style>
  :root{
    color-scheme:dark;
    --ground:#07080c; --ink:#f3ede4; --soft:#aaa59f; --faint:#77747a; --line:rgba(243,237,228,.13);
    --field:rgba(18,19,26,.72);
    --state:#ffab5e;                       /* follows the core: set from script */
    --sans:"Segoe UI Variable Display","Segoe UI","Avenir Next",system-ui,sans-serif;
  }
  *{box-sizing:border-box; margin:0; min-width:0;}
  html,body{height:100%;}
  body{background:var(--ground); color:var(--ink); font:16px/1.55 var(--sans); overflow:hidden;}
  button,input{font:inherit; color:inherit;}
  button{cursor:pointer;}
  :focus-visible{outline:2px solid var(--state); outline-offset:3px;}
  [hidden]{display:none!important;}
  #gl{position:fixed; inset:0; width:100%; height:100%;}

  .app{position:relative; height:100dvh; display:grid; padding:26px 34px 28px; gap:0 40px;
    grid-template:"head head" auto "stage talk" minmax(0,1fr) "ask talk" auto / minmax(0,1fr) minmax(300px,380px);}

  header{grid-area:head; display:flex; align-items:flex-start; justify-content:space-between; gap:20px;}
  h1{font-size:21px; font-weight:600; letter-spacing:.01em; line-height:1.2;}
  #state{display:flex; align-items:center; gap:9px; color:var(--soft); font-size:14px; margin-top:4px;}
  #state i{width:8px; height:8px; border-radius:50%; background:var(--state); box-shadow:0 0 14px var(--state);}
  .right{display:flex; align-items:flex-start; gap:26px;}
  #clock{white-space:nowrap; font-size:32px; font-weight:300; line-height:1; font-variant-numeric:tabular-nums; text-align:right;}
  #date{color:var(--soft); font-size:14px; margin-top:6px; text-align:right;}

  #stage{grid-area:stage; position:relative; touch-action:none; cursor:grab;
    display:flex; flex-direction:column; justify-content:flex-end; align-items:center;}
  #stage.drag{cursor:grabbing;}
  #caption{max-width:34ch; min-height:2.6em; padding-bottom:14px; text-align:center; text-wrap:balance;
    font-size:clamp(20px,2.1vw,30px); line-height:1.3; font-weight:400; text-shadow:0 0 26px var(--ground),0 0 8px var(--ground);
    display:-webkit-box; -webkit-box-orient:vertical; -webkit-line-clamp:3; overflow:hidden; transition:opacity .5s;}
  #caption.live{color:var(--state);}

  .talk{grid-area:talk; display:flex; flex-direction:column; border-left:1px solid var(--line); padding-left:30px; margin-top:26px;}
  #log{flex:1; min-height:0; overflow-y:auto; scrollbar-width:thin; scrollbar-color:var(--line) transparent; padding-right:10px;}
  #log:empty::before{content:'Your conversation will appear here.'; color:var(--faint);}
  #log div{overflow-wrap:anywhere; animation:in .45s cubic-bezier(.2,.8,.2,1);}
  #log .u{color:var(--state); font-size:14px; margin:22px 0 5px;}
  #log .u:first-child{margin-top:0;}
  #log .j{margin-bottom:5px;}
  @keyframes in{from{opacity:0; transform:translateY(8px);}}
  .info{border-top:1px solid var(--line); margin-top:18px; padding-top:16px; display:grid; gap:16px;}
  h2{font-size:14px; font-weight:600; margin-bottom:6px;}
  #tasks ol{list-style:none; padding:0; color:var(--soft); font-size:14px;}
  #tasks li{overflow:hidden; text-overflow:ellipsis; white-space:nowrap;}
  #meters{display:grid; grid-template-columns:repeat(auto-fit,minmax(84px,1fr)); gap:14px;}
  #meters span{display:flex; justify-content:space-between; font-size:13px; color:var(--soft);}
  #meters b{color:var(--ink); font-weight:500; font-variant-numeric:tabular-nums;}
  #meters u{display:block; height:2px; background:var(--line); margin-top:5px;}
  #meters s{display:block; height:100%; background:var(--state); transition:width .8s,background .8s;}

  .ask{grid-area:ask; width:min(720px,100%); justify-self:center;}
  #chips{display:flex; gap:4px 6px; flex-wrap:wrap; justify-content:center; margin-bottom:12px;}
  #chips button{background:none; border:0; color:var(--soft); font-size:14px; padding:6px 11px; border-radius:8px;}
  #chips button:hover{color:var(--ink); background:var(--field);}
  form{display:flex; align-items:center; gap:6px; background:var(--field); border:1px solid var(--line);
    border-radius:18px; padding:7px; backdrop-filter:blur(16px); transition:border-color .3s;}
  form:focus-within{border-color:var(--state);}
  #input{flex:1; background:none; border:0; outline:0; padding:9px 14px;}
  #input::placeholder{color:var(--faint);}
  form button{width:46px; height:46px; border:0; border-radius:12px; background:none; display:grid; place-items:center;}
  form button:hover{background:var(--line);}
  form svg{width:21px; height:21px; fill:none; stroke:currentColor; stroke-width:1.8; stroke-linecap:round; stroke-linejoin:round;}
  #mic{background:var(--ink); color:var(--ground);}
  #mic:hover,#mic.rec{background:var(--state);}

  #sys{position:relative;}
  #sysbtn{background:none; border:1px solid var(--line); border-radius:10px; padding:8px 13px; font-size:14px; color:var(--soft); white-space:nowrap;}
  #sysbtn:hover{color:var(--ink);}
  #syslist{position:absolute; right:0; top:50px; z-index:5; width:300px; background:#12131a; border:1px solid var(--line);
    border-radius:14px; padding:8px 18px; list-style:none; font-size:14px; box-shadow:0 24px 60px #000a;}
  #syslist li{padding:9px 0; border-bottom:1px solid var(--line);}
  #syslist li:last-child{border:0;}
  #syslist b{font-weight:500; display:flex; justify-content:space-between;}
  #syslist em{font-style:normal; color:var(--state);}
  #syslist small{color:var(--faint); font-size:13px;}

  @media (max-width:860px){
    .app{padding:18px 18px 16px; grid-template:"head" auto "stage" minmax(0,1.25fr) "talk" minmax(0,1fr) "ask" auto / minmax(0,1fr);}
    .talk{border-left:0; border-top:1px solid var(--line); padding:14px 0 0; margin:0 0 12px;}
    .info,#date{display:none;}
    #clock{font-size:22px; padding-top:8px;} .right{gap:14px; flex-direction:row-reverse;}
    #caption{padding-bottom:8px; -webkit-line-clamp:2;}
    #chips{flex-wrap:nowrap; justify-content:flex-start; overflow-x:auto; scrollbar-width:none; margin-bottom:8px;} #chips button{flex:none;}
  }
  @media (max-height:640px){#chips{display:none;} .info{display:none;}}
  @media (prefers-reduced-motion:reduce){*{animation:none!important; transition:none!important;}}
</style>
</head>
<body>
<canvas id="gl" aria-hidden="true"></canvas>
<div class="app">
  <header>
    <div><h1 id="name">Jarvis</h1><div id="state" role="status"><i></i><span id="stateText">Waking up</span></div></div>
    <div class="right">
      <div id="sys"><button id="sysbtn" aria-expanded="false" aria-controls="syslist">Systems</button><ul id="syslist" hidden></ul></div>
      <div><div id="clock"></div><div id="date"></div></div>
    </div>
  </header>
  <div id="stage"><p id="caption" aria-live="polite"></p></div>
  <section class="talk" aria-label="Conversation">
    <div id="log" tabindex="0"></div>
    <div class="info">
      <div id="tasks" hidden><h2></h2><ol></ol></div>
      <div id="meters" hidden></div>
    </div>
  </section>
  <div class="ask">
    <div id="chips"></div>
    <form id="form">
      <input id="input" aria-label="Command" placeholder="Ask or tell me something" autocomplete="off">
      <button id="stop" type="button" aria-label="Stop speaking" title="Stop speaking (Esc)" hidden><svg viewBox="0 0 24 24"><rect x="7" y="7" width="10" height="10" rx="1.5"/></svg></button>
      <button id="send" aria-label="Send" title="Send"><svg viewBox="0 0 24 24"><path d="M12 19V5M6 11l6-6 6 6"/></svg></button>
      <button id="mic" type="button" aria-label="Speak" title="Speak"><svg viewBox="0 0 24 24"><rect x="9" y="3" width="6" height="11" rx="3"/><path d="M5.5 11.5a6.5 6.5 0 0 0 13 0M12 18v3"/></svg></button>
    </form>
  </div>
</div>
<script>
const $ = s => document.querySelector(s);
const still = matchMedia('(prefers-reduced-motion:reduce)').matches;
let title = 'Sir';

/* ===================== THE CORE (WebGL) =====================
   One particle cloud holds three shapes and flows between them:
   sphere = ready / speaking, rippling dish = listening, knot = thinking. */
const MODES = {
  idle:      {shape:[1,0,0], a:[1,.42,.13],   b:[1,.76,.42], css:'#ffab5e', energy:.12, spin:.10, text:'Ready'},
  listening: {shape:[0,1,0], a:[.10,.50,1],   b:[.55,.92,1], css:'#7fd4ff', energy:.20, spin:.16, text:'Listening'},
  thinking:  {shape:[0,0,1], a:[.95,.20,.42], b:[1,.72,.50], css:'#ff8f8f', energy:.25, spin:.55, text:'Thinking'},
  speaking:  {shape:[1,0,0], a:[1,.30,.10],   b:[1,.88,.60], css:'#ffc27a', energy:.45, spin:.16, text:'Speaking'},
};
let mode = 'idle', kick = 0, micLevel = 0;
const drag = {on:false, x:0, y:0, yaw:0, pitch:0, vx:0};

(function core(){
  const cv = $('#gl'), gl = cv.getContext('webgl', {antialias:false, alpha:false, powerPreference:'high-performance'});
  if(!gl) return;                                  // the rest of the HUD works without it
  const prog = (v,f) => { const p = gl.createProgram();
    for(const [t,s] of [[gl.VERTEX_SHADER,v],[gl.FRAGMENT_SHADER,f]]){
      const o = gl.createShader(t); gl.shaderSource(o,s); gl.compileShader(o);
      if(!gl.getShaderParameter(o,gl.COMPILE_STATUS)) console.error(gl.getShaderInfoLog(o));
      gl.attachShader(p,o); }
    gl.linkProgram(p); const u = {};
    for(let i=0;i<gl.getProgramParameter(p,gl.ACTIVE_UNIFORMS);i++){ const n=gl.getActiveUniform(p,i).name; u[n]=gl.getUniformLocation(p,n); }
    return {p,u}; };

  const back = prog('attribute vec2 q; void main(){gl_Position=vec4(q,0.,1.);}', `
    precision highp float; uniform vec2 C; uniform float R,E,T; uniform vec3 A,B;
    float h(vec2 p){return fract(sin(dot(p,vec2(12.9898,78.233)))*43758.5453);}
    void main(){
      vec2 d=(gl_FragCoord.xy-C)/R; float r=length(d);
      vec3 c=vec3(.027,.031,.047);
      c+=A*exp(-r*1.15)*(.20+E*.22);
      c+=B*exp(-r*r*7.)*(.16+E*.35);
      c+=A*.05*exp(-pow(d.y*1.5+1.9,2.))*exp(-d.x*d.x*.12);
      c+=(h(gl_FragCoord.xy+fract(T)*61.)-.5)*.014;
      gl_FragColor=vec4(c,1.); }`);

  const cloud = prog(`
    precision highp float;
    attribute vec3 s,d,k; attribute vec4 r;            /* sphere, dish, knot, (random, kind, size, phase) */
    uniform vec3 W; uniform vec2 C,V,O; uniform float R,E,L,T,Q,P,X; varying vec3 c; varying float a;
    uniform vec3 A,B;
    float n(vec3 p){ return sin(p.x*2.7+T*.7+sin(p.y*2.1-T*.4)*1.6)*sin(p.y*3.1-T*.5+sin(p.z*2.6+T*.3)*1.5)*.6
                          + sin(p.z*5.3+T*.9+sin(p.x*4.7)*1.3)*sin(p.y*5.9+p.x*3.1-T*.6)*.4; }
    mat3 ry(float t){float x=cos(t),y=sin(t);return mat3(x,0.,-y,0.,1.,0.,y,0.,x);}
    mat3 rx(float t){float x=cos(t),y=sin(t);return mat3(1.,0.,0.,0.,x,y,0.,-y,x);}
    void main(){
      vec3 w=smoothstep(r.x*.45,r.x*.45+.55,W);         /* particles leave at different moments */
      w/=max(w.x+w.y+w.z,.001);
      float f=n(s*1.15), vein=pow(1.-abs(f),7.);
      vec3 S=s*(1.+f*(.07+E*.36)+E*.10*sin(s.y*9.-T*6.));
      float q=length(d.xz);
      vec3 D=d; D.y+=sin(q*13.-T*7.)*(.03+L*.34)*exp(-q*.7)*(1.-exp(-q*5.));
      vec3 p=S*w.x+D*w.y+k*w.z;
      if(r.y>1.5) p=ry(T*(.05+.2*r.x))*s;
      if(r.y>1.5&&r.y<2.5){ float x=p.x; p.x=x*.913-p.y*.408; p.y=x*.408+p.y*.913; }               /* ring and dust keep their orbit */
      p*=1.+(1.-Q)*(2.+6.*r.x);                         /* waking up: gather from far away */
      p=ry((1.-Q)*3.*(1.-r.x))*p;
      p=rx(O.y)*ry(O.x)*p;
      float z=3.6/(3.6-p.z);
      gl_Position=vec4((C+p.xy*R*z)/V*2.-1.,0.,1.);
      float depth=smoothstep(-1.4,1.2,p.z);
      gl_PointSize=max(1.,r.z*z*P*(.7+.6*depth));
      float hot=r.y<.5? vein : r.y<1.5? .75 : .35;
      hot=mix(hot,.45+.4*sin(q*13.-T*7.),w.y*step(r.y,1.5));
      c=mix(A,B,clamp(hot*1.2,0.,1.))+vec3(1.,.95,.9)*hot*hot*.35;
      a=(r.y>1.5? .22+.4*depth : (.10+.62*hot)*(.25+.85*depth))*(.55+.45*Q)*(1.+E*.6);
      a*=.75+.25*sin(T*2.+r.w);
      a*=1.-.85*smoothstep(X-30.,X+30.,gl_Position.x*V.x*.5+V.x*.5);   /* keep the conversation clear */
    }`, `
    precision mediump float; varying vec3 c; varying float a;
    void main(){ float d=length(gl_PointCoord-.5)*2.; float g=max(0.,1.-d); gl_FragColor=vec4(c*a*g*g*1.5,1.); }`);

  /* ---- build the particles ---- */
  const N = innerWidth<860 ? 16000 : 30000, F = 13, data = new Float32Array(N*F), rnd = Math.random, TAU = Math.PI*2;
  const gauss = () => (rnd()+rnd()+rnd()-1.5)*.67;
  for(let i=0;i<N;i++){
    const u=i/N, kind = u<.70?0 : u<.80?1 : u<.95?2 : 3, o=i*F;
    let z=rnd()*2-1, t=rnd()*TAU, m=Math.sqrt(1-z*z), sx=m*Math.cos(t), sy=z, sz=m*Math.sin(t);
    if(kind===1){ const q=.40*Math.cbrt(rnd()); sx*=q; sy*=q; sz*=q; }
    if(kind===2){ const band=rnd()<.6 ? 1.52+gauss()*.035 : 1.72+gauss()*.07;     // a thin tilted ring
      sx=Math.cos(t)*band; sy=gauss()*.012; sz=Math.sin(t)*band; }
    if(kind===3){ const q=1.3+rnd()*1.5; sx*=q; sy*=q; sz*=q; }
    const dr=1.35*Math.sqrt(rnd()), da=rnd()*TAU;
    const kt=rnd()*TAU, kr=(2+Math.cos(3*kt))*.37, tube=.13*Math.sqrt(rnd()), ka=rnd()*TAU;
    data.set([sx,sy,sz, dr*Math.cos(da),gauss()*.03,dr*Math.sin(da),
      (kr+tube*Math.cos(ka))*Math.cos(2*kt), (kr+tube*Math.cos(ka))*Math.sin(2*kt), Math.sin(3*kt)*.40+tube*Math.sin(ka),
      rnd(), kind, (kind===2?1.5:kind===1?3.2:2.2)*(.6+rnd()*.9), rnd()*TAU], o);
  }
  const buf=gl.createBuffer(); gl.bindBuffer(gl.ARRAY_BUFFER,buf); gl.bufferData(gl.ARRAY_BUFFER,data,gl.STATIC_DRAW);
  const quad=gl.createBuffer(); gl.bindBuffer(gl.ARRAY_BUFFER,quad); gl.bufferData(gl.ARRAY_BUFFER,new Float32Array([-1,-1,3,-1,-1,3]),gl.STATIC_DRAW);
  const attr=(p,n,size,stride,off)=>{ const l=gl.getAttribLocation(p,n); gl.enableVertexAttribArray(l); gl.vertexAttribPointer(l,size,gl.FLOAT,false,stride*4,off*4); };

  let dpr=1, cx=0, cy=0, R=1, edge=0;
  function fit(){ dpr=Math.min(devicePixelRatio||1,2); cv.width=innerWidth*dpr; cv.height=innerHeight*dpr;
    const b=$('#stage').getBoundingClientRect(), cap=$('#caption').offsetHeight, h=b.height-cap;
    cx=(b.left+b.width/2)*dpr; cy=(innerHeight-(b.top+h/2))*dpr; edge=(innerWidth>860?b.right+20:innerWidth+99)*dpr; R=Math.max(40,Math.min(b.width/3.9,h/2.75))*dpr; }
  fit(); addEventListener('resize',fit); new ResizeObserver(fit).observe($('#stage'));

  const now={shape:[1,0,0], a:[...MODES.idle.a], b:[...MODES.idle.b], energy:.12, spin:.1, level:0};
  let last=0, T=0, wake=still?1:0, yaw=.5;
  function frame(ts){
    const dt=Math.min((ts-last)/1000||.016,.05); last=ts;
    const m=MODES[mode], e=1-Math.exp(-dt*3.2), mix=(x,y)=>x+(y-x)*e;
    for(let i=0;i<3;i++){ now.shape[i]=mix(now.shape[i],m.shape[i]); now.a[i]=mix(now.a[i],m.a[i]); now.b[i]=mix(now.b[i],m.b[i]); }
    now.spin=mix(now.spin,m.spin); kick*=Math.exp(-dt*5);
    now.energy+=(m.energy+kick*.45-now.energy)*(1-Math.exp(-dt*11));
    now.level+=(micLevel-now.level)*(1-Math.exp(-dt*14));
    wake=Math.min(1,wake+dt/2.4); const Q=1-Math.pow(1-wake,4);
    T+=dt*(still?.12:1);
    if(!drag.on){ yaw+=dt*(still?0:now.spin)+drag.vx; drag.vx*=.94; drag.pitch*=.985; }
    gl.viewport(0,0,cv.width,cv.height); gl.disable(gl.BLEND);
    const set=o=>{ gl.useProgram(o.p); gl.uniform2f(o.u.C,cx,cy); gl.uniform1f(o.u.R,R); gl.uniform1f(o.u.E,now.energy+now.level*.3);
      gl.uniform1f(o.u.T,T); gl.uniform3fv(o.u.A,now.a); gl.uniform3fv(o.u.B,now.b); };
    set(back); gl.bindBuffer(gl.ARRAY_BUFFER,quad); attr(back.p,'q',2,2,0); gl.drawArrays(gl.TRIANGLES,0,3);
    set(cloud); gl.enable(gl.BLEND); gl.blendFunc(gl.ONE,gl.ONE);
    gl.uniform3fv(cloud.u.W,now.shape); gl.uniform2f(cloud.u.V,cv.width,cv.height); gl.uniform2f(cloud.u.O,yaw+drag.yaw,.38+drag.pitch);
    gl.uniform1f(cloud.u.X,edge); gl.uniform1f(cloud.u.L,now.level); gl.uniform1f(cloud.u.Q,Q); gl.uniform1f(cloud.u.P,R/190+dpr*.35);
    gl.bindBuffer(gl.ARRAY_BUFFER,buf);
    attr(cloud.p,'s',3,F,0); attr(cloud.p,'d',3,F,3); attr(cloud.p,'k',3,F,6); attr(cloud.p,'r',4,F,9);
    gl.drawArrays(gl.POINTS,0,N);
    requestAnimationFrame(frame);
  }
  requestAnimationFrame(frame);
})();

const stage=$('#stage');
stage.onpointerdown=e=>{ drag.on=true; drag.x=e.clientX; drag.y=e.clientY; stage.setPointerCapture(e.pointerId); stage.classList.add('drag'); };
stage.onpointermove=e=>{ if(!drag.on) return; const dx=(e.clientX-drag.x)*.008; drag.yaw+=dx; drag.vx=dx*.6;
  drag.pitch=Math.max(-1.2,Math.min(1.2,drag.pitch+(e.clientY-drag.y)*.008)); drag.x=e.clientX; drag.y=e.clientY; };
stage.onpointerup=stage.onpointercancel=()=>{ drag.on=false; stage.classList.remove('drag'); };

/* ===================== STATE + CONVERSATION ===================== */
function setMode(m){ mode=m; $('#stateText').textContent=MODES[m].text; $('#stop').hidden=m!=='speaking';
  document.documentElement.style.setProperty('--state',MODES[m].css); }
function caption(text,live){ const c=$('#caption'); c.textContent=text; c.classList.toggle('live',!!live); }
function add(text,who){ const d=document.createElement('div'); d.className=who; d.textContent=text;
  const l=$('#log'); l.appendChild(d); while(l.children.length>80) l.firstChild.remove(); l.scrollTop=l.scrollHeight; }

/* ===================== VOICE OUT ===================== */
const synth=window.speechSynthesis; let voice=null, turn=0;
function pickVoice(){ const v=synth.getVoices();
  voice=v.find(x=>/uk english male|daniel|ryan|arthur|george/i.test(x.name))||v.find(x=>x.lang==='en-GB')||v.find(x=>/^en/.test(x.lang))||null; }
if(synth){ pickVoice(); synth.onvoiceschanged=pickVoice; }
let endSpeech=null;
function say(text){ return new Promise(done=>{
  // Browsers sometimes never report the end of speech, so there is always a time limit.
  const readable=Math.min(2600,700+text.length*28), limit=4000+text.length*110;
  let timer; const end=()=>{ clearTimeout(timer); endSpeech=null; done(); }; endSpeech=end;
  if(!synth||!synth.getVoices().length){ kick=1; timer=setTimeout(end,readable); return; }
  const u=new SpeechSynthesisUtterance(text); if(voice) u.voice=voice; u.rate=1.03; u.pitch=.92;
  u.onstart=()=>{kick=1;}; u.onboundary=()=>{kick=1;}; u.onend=end; u.onerror=end;
  timer=setTimeout(end,limit); synth.speak(u); }); }
function hush(){ turn++; if(synth) synth.cancel(); if(endSpeech) endSpeech(); }
async function speakLines(lines){ const mine=++turn;
  lines.forEach(l=>add(l,'j'));
  for(const l of lines){ if(mine!==turn) return; setMode('speaking'); caption(l);
    await say(l.replace(/(password: )\S+$/,'password is on screen.')); }
  if(mine===turn) setMode('idle'); }

/* ===================== COMMANDS ===================== */
async function send(q){ q=(q||'').trim(); if(!q) return;
  hush(); const mine=turn; add(q,'u'); $('#input').value=''; caption(''); setMode('thinking');
  let lines;
  try{ const r=await fetch('/api/command',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({query:q})});
    if(!r.ok) throw 0; lines=(await r.json()).responses||[]; }
  catch(_){ lines=['I can\'t reach the program behind this page. Check that jarvis.py is still running, then try again.']; }
  refresh();
  if(mine!==turn){ lines.forEach(l=>add(l,'j')); return; }      // a newer command took over
  if(lines.length) speakLines(lines); else setMode('idle'); }
$('#form').onsubmit=e=>{ e.preventDefault(); send($('#input').value); };
$('#stop').onclick=()=>{ hush(); setMode('idle'); };
addEventListener('keydown',e=>{ if(e.key==='Escape'){ $('#syslist').hidden=true; $('#sysbtn').setAttribute('aria-expanded',false);
  if(mode==='speaking') $('#stop').click(); if(mode==='listening') rec.abort(); } });
for(const c of ['Good morning','What time is it','Todo list','Tell me a joke','Help']){
  const b=document.createElement('button'); b.type='button'; b.textContent=c; b.onclick=()=>send(c); $('#chips').appendChild(b); }

/* ===================== VOICE IN ===================== */
const SR=window.SpeechRecognition||window.webkitSpeechRecognition; let rec=null, meter=null;
async function openMeter(){ try{                                    // drives the ripples with your real voice level
  const s=await navigator.mediaDevices.getUserMedia({audio:true});
  if(mode!=='listening'){ s.getTracks().forEach(t=>t.stop()); return; }
  const ctx=new AudioContext(), an=ctx.createAnalyser(); an.fftSize=512; ctx.createMediaStreamSource(s).connect(an);
  const d=new Uint8Array(an.fftSize); meter={s,ctx};
  (function read(){ if(!meter) return; an.getByteTimeDomainData(d); let x=0; for(const v of d) x+=(v-128)**2;
    micLevel=Math.min(1,Math.sqrt(x/d.length)/22); requestAnimationFrame(read); })();
}catch(_){} }
function closeMeter(){ if(meter){ meter.s.getTracks().forEach(t=>t.stop()); meter.ctx.close(); meter=null; } micLevel=0; }
if(SR){ rec=new SR(); rec.lang='en-IN'; rec.interimResults=true; let heard='', failed='';
  rec.onstart=()=>{ heard=failed=''; $('#mic').classList.add('rec'); setMode('listening'); caption('Go ahead, I\'m listening.'); openMeter(); };
  rec.onresult=e=>{ heard=[...e.results].map(r=>r[0].transcript).join(''); caption(heard,true); };
  rec.onerror=e=>{ failed={'not-allowed':'The microphone is blocked. Allow it from the icon beside the address bar.',
    'no-speech':'I didn\'t hear anything. Press the microphone and try again.',
    'network':'Voice recognition needs an internet connection. You can still type.',
    'audio-capture':'I can\'t find a microphone. You can still type.'}[e.error]||''; };
  rec.onend=()=>{ closeMeter(); $('#mic').classList.remove('rec'); if(mode!=='listening') return;
    setMode('idle'); if(heard&&!failed) send(heard); else caption(failed); };
}
$('#mic').onclick=()=>{ if(!rec){ caption('Voice input needs Chrome or Edge. You can still type.'); return; }
  if(mode==='listening'){ rec.stop(); return; } hush(); try{ rec.start(); }catch(_){} };

/* ===================== LIVE DETAILS ===================== */
function clock(){ const n=new Date(); $('#clock').textContent=n.toLocaleTimeString([],{hour:'numeric',minute:'2-digit'});
  $('#date').textContent=n.toLocaleDateString([],{weekday:'long',day:'numeric',month:'long'}); }
clock(); setInterval(clock,1000);
async function refresh(){ try{ const s=await (await fetch('/api/status')).json();
  const el=(t,x)=>{ const n=document.createElement(t); n.textContent=x; return n; };
  $('#tasks').hidden=!s.tasks.length; $('#tasks h2').textContent=s.tasks.length+(s.tasks.length===1?' task to do':' tasks to do');
  $('#tasks ol').replaceChildren(...s.tasks.slice(0,4).map(t=>el('li',t)));
  $('#meters').hidden=!s.meters.length;
  $('#meters').replaceChildren(...s.meters.map(([n,v])=>{ const d=el('div',''), r=el('span',n), u=el('u',''), f=el('s','');
    r.append(el('b',Math.round(v)+'%')); f.style.width=v+'%'; u.append(f); d.append(r,u); return d; }));
}catch(_){} }
refresh(); setInterval(refresh,4000);
setInterval(async()=>{ try{ const d=await (await fetch('/api/events')).json(), l=d.events.map(e=>e.text);
  if(!l.length) return; if(mode==='idle') speakLines(l); else l.forEach(t=>add(t,'j')); }catch(_){} },4000);

$('#sysbtn').onclick=()=>{ const l=$('#syslist'); l.hidden=!l.hidden; $('#sysbtn').setAttribute('aria-expanded',!l.hidden); };
(async()=>{ let c={}; try{ c=await (await fetch('/api/capabilities')).json(); }catch(_){}
  title=c.user_title||title; $('#name').textContent=c.assistant_name||'Jarvis';
  const list=[['Voice input',!!SR,'Open this page in Chrome or Edge'],['Spoken replies',!!synth,'Not supported by this browser'],
    ['AI brain',c.gemini,'Add GROQ_API_KEY to your .env file'],['Weather',c.weather,'Add OPENWEATHER_API_KEY to your .env file'],
    ['Wikipedia',c.wikipedia,'pip install wikipedia'],['System meters',c.psutil,'pip install psutil'],
    ['Spotify',c.spotify,'Add your Spotify keys to your .env file'],['Calendar',c.calendar,'pip install -r requirements.txt']];
  $('#sysbtn').textContent=list.filter(x=>x[1]).length+' of '+list.length+' systems on';
  $('#syslist').replaceChildren(...list.map(([n,on,fix])=>{ const li=document.createElement('li'), b=document.createElement('b');
    b.textContent=n; const e=document.createElement(on?'em':'small'); e.textContent=on?'On':'Off'; b.append(e); li.append(b);
    if(!on){ const s=document.createElement('small'); s.textContent=fix; li.append(s); } return li; }));
  const h=new Date().getHours();
  setTimeout(()=>{ if(mode!=='idle'||$('#log').children.length) return; setMode('idle');
    caption(`Good ${h<12?'morning':h<18?'afternoon':'evening'}, ${title}. What can I do for you?`); },still?0:1500);
  $('#input').focus();
})();
</script>
</body>
</html>
"""


def _web_capabilities():
    return {
        "assistant_name": ASSISTANT_NAME,
        "user_title": USER_TITLE,
        "speech_recognition": HAS_SR,
        "text_to_speech": HAS_TTS,
        "gemini": active_ai_provider() is not None,
        "ai_provider": active_ai_provider() or "none",
        "wikipedia": HAS_WIKI,
        "psutil": HAS_PSUTIL,
        "weather": bool(WEATHER_API_KEY),
        "spotify": HAS_SPOTIFY and bool(SPOTIFY_CLIENT_ID),
        "calendar": HAS_GCAL,
    }


def _web_status():
    """Real figures for the HUD: open tasks, plus machine load if psutil exists."""
    tasks = [t["task"] for t in _load_json(TODO_FILE, []) if not t["done"]]
    meters = []
    if HAS_PSUTIL:
        try:
            meters = [["CPU", psutil.cpu_percent(interval=None)],
                      ["Memory", psutil.virtual_memory().percent]]
            battery = getattr(psutil, "sensors_battery", lambda: None)()
            if battery is not None:
                meters.append(["Battery", battery.percent])
        except Exception as e:
            print(f"Status error: {e}")
    return {"tasks": tasks, "meters": meters}


def _make_handler():
    from http.server import BaseHTTPRequestHandler

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, code, body, ctype="application/json"):
            if isinstance(body, (dict, list)):
                body = json.dumps(body).encode()
            elif isinstance(body, str):
                body = body.encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path in ("/", "/index.html"):
                self._send(200, HUD_HTML, "text/html; charset=utf-8")
            elif self.path == "/api/capabilities":
                self._send(200, _web_capabilities())
            elif self.path == "/api/status":
                self._send(200, _web_status())
            elif self.path == "/api/events":
                self._send(200, {"events": drain_events()})
            else:
                self._send(404, {"error": "not found"})

        def do_POST(self):
            if self.path != "/api/command":
                self._send(404, {"error": "not found"})
                return
            # Only this page may send commands, not other sites open in the browser.
            origin = self.headers.get("Origin")
            if origin and origin != f"http://{self.headers.get('Host')}":
                self._send(403, {"error": "forbidden"})
                return
            try:
                length = int(self.headers.get("Content-Length", 0))
                data = json.loads(self.rfile.read(length) or "{}")
            except Exception:
                self._send(400, {"error": "bad request"})
                return
            self._send(200, process_command(data.get("query", "")))

    return Handler


def run_web(args):
    from http.server import ThreadingHTTPServer

    print_capabilities()
    threading.Thread(target=_reminder_worker, daemon=True).start()
    server = ThreadingHTTPServer((args.host, args.port), _make_handler())
    url = f"http://{args.host}:{args.port}"
    print("=" * 50)
    print(f"  {ASSISTANT_NAME} HUD is online at  {url}")
    print("  Open that address in Chrome or Edge for voice.")
    print("  Press Ctrl+C (or stop in PyCharm) to shut down.")
    print("=" * 50)
    if not args.no_browser:
        try:
            webbrowser.open(url)
        except Exception:
            pass
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print(f"\nShutting down {ASSISTANT_NAME}. Goodbye.")
        server.shutdown()


def main():
    parser = argparse.ArgumentParser(description=f"{ASSISTANT_NAME} assistant")
    parser.add_argument("--cli", action="store_true",
                        help="run the terminal assistant instead of the web HUD")
    parser.add_argument("--text", action="store_true", help="CLI: force text mode")
    parser.add_argument("--voice", action="store_true", help="CLI: force voice mode")
    parser.add_argument("--no-gui", action="store_true", help="CLI: no Tk status window")
    parser.add_argument("--host", default="127.0.0.1", help="web host")
    parser.add_argument("--port", type=int, default=5000, help="web port")
    parser.add_argument("--no-browser", action="store_true",
                        help="web: don't auto-open a browser tab")
    args = parser.parse_args()

    # Default (e.g. clicking Run in PyCharm) launches the Iron Man HUD.
    if args.cli or args.text or args.voice:
        run_cli(args)
    else:
        run_web(args)


if __name__ == "__main__":
    main()
