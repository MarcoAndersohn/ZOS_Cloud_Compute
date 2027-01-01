import physics_engine as pe
import os
import shutil
import subprocess
import time
import glob
import re
import sys
import json
import ast
import hashlib
import traceback
import requests
import csv
import psutil
import math
import signal
import resource
try:
    resource.setrlimit(resource.RLIMIT_STACK, (resource.RLIM_INFINITY, resource.RLIM_INFINITY))
except Exception:
    pass
from datetime import datetime
from zoneinfo import ZoneInfo

# Optionale Azure AI / OpenAI SDKs (sanfter Fallback, falls Paket noch fehlt)
try:
    from azure.identity import DefaultAzureCredential
    from azure.ai.projects import AIProjectClient
    HAS_AZURE_PROJECTS = True
except ImportError:
    HAS_AZURE_PROJECTS = False

try:
    from openai import OpenAI
    HAS_OPENAI = True
except ImportError:
    HAS_OPENAI = False

# =============================================================================
# 0. LIVE-LOGGING
# =============================================================================
sys.stdout.reconfigure(line_buffering=True)
sys.stderr.reconfigure(line_buffering=True)

def truncate_log(log_path, max_size_mb=1.0):
    if not os.path.exists(log_path): return
    max_bytes = int(max_size_mb * 1024 * 1024)
    if os.path.getsize(log_path) > max_bytes:
        try:
            with open(log_path, 'rb') as f:
                f.seek(-max_bytes, 2)
                content = f.read()
            with open(log_path, 'wb') as f:
                f.write(content)
            print(f"✂️ Logfile {os.path.basename(log_path)} auf {max_size_mb} MB gekürzt.")
        except Exception as e:
            print(f"⚠️ Konnte Logfile nicht kürzen: {e}")

# =============================================================================
# 1. KONFIGURATION
# =============================================================================
try:
    TELEGRAM_TOKEN = open("/home/marco/.telegram_token").read().strip()
except Exception:
    TELEGRAM_TOKEN = ""
    print("⚠️ Telegram-Token Datei nicht gefunden!")

try:
    AZURE_OPENAI_KEY = open("/home/marco/.azure_openai_key").read().strip()
except Exception:
    AZURE_OPENAI_KEY = ""

TELEGRAM_CHAT_ID = "711461437"
TELEGRAM_QUEUE_FILE = "/home/marco/.telegram_queue.txt"
QUIET_HOURS_START = 22  # 22:00 Uhr (Europe/Berlin)
QUIET_HOURS_END = 9     # 09:00 Uhr (Europe/Berlin)

LOGIC_APP_NAME = "AutoRestart-Supraleiter"
RESOURCE_GROUP = "rg-supraleiter-se"
DOS_THRESHOLD = 0.05

DETECTED_CORES = os.cpu_count() or 4
DEFAULT_CORES = str(DETECTED_CORES)
SAFE_CORES = str(max(1, DETECTED_CORES // 2))
PHASE3_OOM_CORES = "1"
MEMORY_LIMIT_PERCENT = 88.0
MAX_BFGS_STEPS = 100
MAX_RETRIES_LEVEL = 3

# KI-Agent Konfiguration (Persistenter Thread über alle Materialien)
AI_ENABLED = True
AI_PROJECT_ENDPOINT = "https://zos-supraleiter-ai.services.ai.azure.com/api/projects/rg-supraleiter-se-proj"
AI_OPENAI_ENDPOINT = "https://zos-supraleiter-ai.openai.azure.com/openai/v1"
AI_AGENT_NAME = "supraleiterAI"
AI_MODEL_DEPLOYMENT = "DeepSeek-V4-Pro"
AI_CONVERSATION_FILE = "/home/marco/.supraleiter_agent_conversation"
AI_HISTORY_FALLBACK_FILE = "/home/marco/.supraleiter_agent_history.json"
AI_IDLE_CHECK_SECONDS = 600        # 10 Min: CPU < 5% und kein Log-Fortschritt -> KI fragen
AI_STALL_CHECK_SECONDS = 1800      # 30 Min: Kein Log-Fortschritt trotz CPU -> KI fragen
MAX_AI_PATCHES_PER_JOB = 6         # Agent darf bis zu 5x pro Material iterieren, bis Tc steht
ALLOW_AUTO_PYTHON_PATCH = True    # False = speichert Code-Patch sicher als Datei; True = patcht nach AST-Prüfung

FORCE_RETRY_LIST = []

WORK_DIR = os.path.dirname(os.path.abspath(__file__))
INPUTS_DIR = os.path.join(WORK_DIR, "Inputs")
PSEUDO_DIR = os.path.join(WORK_DIR, "pseudo")
SIGNAL_FILE = os.path.join(WORK_DIR, "rechnung_fertig.txt")
CSV_FILE = os.path.join(WORK_DIR, "Final_Electronic_Check.csv")

TXT_LOG_FILE = os.path.join(WORK_DIR, "pipeline_output.txt")
BACKUP_LOG_FILE = os.path.join(WORK_DIR, "pipeline_output_backup.txt")

# Feste Pfade für QE 7.6
PW_EXE = "/home/marco/qe-source/bin/pw.x"
PH_EXE = "/home/marco/qe-source/bin/ph.x"
DOS_EXE = "/home/marco/qe-source/bin/dos.x"
Q2R_EXE = "/home/marco/qe-source/bin/q2r.x"
MATDYN_EXE = "/home/marco/qe-source/bin/matdyn.x"

# Standard-Atommassen (IUPAC, in u) zur Korrektur fehlerhafter 1.00-Einträge
STANDARD_ATOMIC_MASSES = {
    "H": 1.008, "He": 4.0026, "Li": 6.94, "Be": 9.0122, "B": 10.81, "C": 12.011,
    "N": 14.007, "O": 15.999, "F": 18.998, "Ne": 20.180, "Na": 22.990, "Mg": 24.305,
    "Al": 26.982, "Si": 28.085, "P": 30.974, "S": 32.06, "Cl": 35.45, "Ar": 39.948,
    "K": 39.098, "Ca": 40.078, "Sc": 44.956, "Ti": 47.867, "V": 50.942, "Cr": 51.996,
    "Mn": 54.938, "Fe": 55.845, "Co": 58.933, "Ni": 58.693, "Cu": 63.546, "Zn": 65.38,
    "Ga": 69.723, "Ge": 72.630, "As": 74.922, "Se": 78.971, "Br": 79.904, "Kr": 83.798,
    "Rb": 85.468, "Sr": 87.62, "Y": 88.906, "Zr": 91.224, "Nb": 92.906, "Mo": 95.95,
    "Tc": 98.0, "Ru": 101.07, "Rh": 102.91, "Pd": 106.42, "Ag": 107.87, "Cd": 112.41,
    "In": 114.82, "Sn": 118.71, "Sb": 121.76, "Te": 127.60, "I": 126.90, "Xe": 131.29,
    "Cs": 132.91, "Ba": 137.33, "La": 138.91, "Ce": 140.12, "Pr": 140.91, "Nd": 144.24,
    "Pm": 145.0, "Sm": 150.36, "Eu": 151.96, "Gd": 157.25, "Tb": 158.93, "Dy": 162.50,
    "Ho": 164.93, "Er": 167.26, "Tm": 168.93, "Yb": 173.05, "Lu": 174.97, "Hf": 178.49,
    "Ta": 180.95, "W": 183.84, "Re": 186.21, "Os": 190.23, "Ir": 192.22, "Pt": 195.08,
    "Au": 196.97, "Hg": 200.59, "Tl": 204.38, "Pb": 207.2, "Bi": 208.98, "Th": 232.04,
    "Pa": 231.04, "U": 238.03
}

# =============================================================================
# 2. HELFER, TELEGRAM-NACHTRUHE, GIT & CLEANUP
# =============================================================================
def backup_log_file():
    truncate_log(TXT_LOG_FILE, max_size_mb=1.0)
    if os.path.exists(TXT_LOG_FILE):
        try: shutil.copy(TXT_LOG_FILE, BACKUP_LOG_FILE)
        except: pass

def _get_berlin_now():
    try:
        return datetime.now(ZoneInfo("Europe/Berlin"))
    except Exception:
        return datetime.now()

def is_quiet_hours():
    hour = _get_berlin_now().hour
    return hour >= QUIET_HOURS_START or hour < QUIET_HOURS_END

def _split_telegram_text(text, max_len=3800):
    text = str(text)
    if len(text) <= max_len:
        return [text]
    chunks, current = [], ""
    for line in text.splitlines(keepends=True):
        while len(line) > max_len:
            if current:
                chunks.append(current.rstrip("\n"))
                current = ""
            chunks.append(line[:max_len])
            line = line[max_len:]
        if len(current) + len(line) > max_len:
            chunks.append(current.rstrip("\n"))
            current = line
        else:
            current += line
    if current.strip():
        chunks.append(current.rstrip("\n"))
    if len(chunks) > 1:
        total = len(chunks)
        chunks = [f"[{i}/{total}]\n{c}" for i, c in enumerate(chunks, 1)]
    return chunks

def _post_telegram(text):
    if not TELEGRAM_TOKEN:
        return False
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    for part in _split_telegram_text(text, max_len=3800):
        try:
            payload = {"chat_id": TELEGRAM_CHAT_ID, "text": part}
            resp = requests.post(url, data=payload, timeout=15)
            if resp.status_code != 200:
                print(f"⚠️ Telegram API Fehler {resp.status_code}: {resp.text[:200]}")
                return False
        except Exception as e:
            print(f"⚠️ Telegram Sendefehler: {e}")
            return False
    return True

def flush_telegram_queue(force=False):
    """Sendet alle gepufferten Nacht-Nachrichten, sobald die Nachtruhe vorbei ist."""
    if (not force and is_quiet_hours()) or not os.path.exists(TELEGRAM_QUEUE_FILE):
        return
    try:
        with open(TELEGRAM_QUEUE_FILE, "r", encoding="utf-8") as f:
            lines = [line.strip() for line in f if line.strip()]
        if not lines:
            os.remove(TELEGRAM_QUEUE_FILE)
            return

        chunks, current = [], "☀️ Nacht-Zusammenfassung (HPC):\n"
        for line in lines:
            if len(current) + len(line) + 1 > 3800:
                chunks.append(current)
                current = ""
            current += line + "\n"
        if current:
            chunks.append(current)

        for chunk in chunks:
            if not _post_telegram(chunk):
                return

        os.remove(TELEGRAM_QUEUE_FILE)
    except Exception as e:
        print(f"⚠️ Telegram-Queue Flush Fehler: {e}")

def send_notification(message, force=False, flush_queue=True):
    if not TELEGRAM_TOKEN:
        return
    timestamp = _get_berlin_now().strftime("%H:%M")
    if is_quiet_hours() and not force:
        try:
            with open(TELEGRAM_QUEUE_FILE, "a", encoding="utf-8") as f:
                f.write(f"[{timestamp}] {message}\n")
                f.flush()
                os.fsync(f.fileno())
            print(f"      🌙 Nachtruhe ({timestamp}): Telegram-Nachricht gepuffert.")
        except Exception as e:
            print(f"⚠️ Konnte Telegram-Nachricht nicht puffern: {e}")
        return

    if flush_queue:
        flush_telegram_queue(force=force)
    _post_telegram(f"🛡️ HPC: {message}")

def set_logic_app_state(state="Enabled"):
    az_cmd = shutil.which("az") or "/usr/bin/az"
    if not os.path.exists(az_cmd): return
    try:
        subprocess.run([az_cmd, "logic", "workflow", "set-state", "--resource-group", RESOURCE_GROUP, "--name", LOGIC_APP_NAME, "--state", state], capture_output=True, timeout=30)
    except Exception: pass

def kill_process_tree(pid):
    try:
        parent = psutil.Process(pid)
        children = parent.children(recursive=True)
        for child in reversed(children):
            try: child.kill()
            except psutil.NoSuchProcess: pass
        parent.kill()
        print(f"      🧹 Stammbaum-Mörder hat Prozessbaum (PID {pid}) sauber beendet.")
    except psutil.NoSuchProcess: pass

def get_process_tree_cpu(pid, sample_seconds=1.0):
    """Misst die kumulierte CPU-Auslastung (in %) des MPI-Prozessbaums."""
    try:
        parent = psutil.Process(pid)
        procs = [parent] + parent.children(recursive=True)
        for p in procs:
            try: p.cpu_percent(interval=None)
            except (psutil.NoSuchProcess, psutil.AccessDenied): pass
        time.sleep(sample_seconds)
        total_cpu = 0.0
        for p in procs:
            try: total_cpu += p.cpu_percent(interval=None)
            except (psutil.NoSuchProcess, psutil.AccessDenied): pass
        return total_cpu
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        return 0.0

def _file_sha256(path):
    h = hashlib.sha256()
    try:
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(8192), b""):
                h.update(chunk)
        return h.hexdigest()
    except Exception:
        return None

def initial_git_pull():
    script_path = os.path.abspath(__file__)
    before_hash = _file_sha256(script_path)
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    try:
        subprocess.run(["git", "pull", "origin", "main", "--strategy-option=ours", "--no-rebase"], cwd=WORK_DIR, env=env, timeout=60, capture_output=True)
    except Exception as e:
        print(f"⚠️ Initialer Git Pull Fehler: {e}")
    after_hash = _file_sha256(script_path)
    if before_hash and after_hash and before_hash != after_hash:
        print("🔄 All_in_One_Pipeline.py wurde per Git aktualisiert -> Starte neue Version sofort neu...")
        sys.stdout.flush()
        sys.stderr.flush()
        os.environ["ZOS_AI_RESTART"] = "1"; os.execv(sys.executable, [sys.executable] + sys.argv)

def git_sync(message):
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    lock_file = os.path.join(WORK_DIR, ".git", "index.lock")
    try:
        subprocess.run(["git", "config", "credential.helper", "store"], cwd=WORK_DIR, env=env, timeout=10)
        if os.path.exists(lock_file):
            lock_age = time.time() - os.path.getmtime(lock_file)
            if lock_age > 60:
                os.remove(lock_file)
                print("⚠️ Stale index.lock entfernt.")
        
        subprocess.run(["git", "add", "."], cwd=WORK_DIR, env=env, timeout=30)
        subprocess.run(["git", "commit", "-m", message], cwd=WORK_DIR, capture_output=True, env=env, timeout=30)
        subprocess.run(["git", "pull", "origin", "main", "--strategy-option=ours", "--no-rebase"], cwd=WORK_DIR, env=env, timeout=60, capture_output=True)
        subprocess.run(["git", "push", "origin", "main"], cwd=WORK_DIR, env=env, timeout=60)
    except Exception as e:
        print(f"⚠️ Git Fehler: {e}")

def print_error_log(output_file, label="QE ERROR LOG"):
    if not os.path.exists(output_file): return
    try:
        err_lines = open(output_file, errors='ignore').read().strip().split('\n')
        snippet   = err_lines[-50:]
        print(f"      --- {label} ---")
        print("      " + "\n      ".join(snippet))
        print("      " + "-" * 20)
    except: pass

# =============================================================================
# 2B. KI-SUPERVISOR (AUTONOM BIS Tc ÜBER FOUNDRY AGENT supraleiterAI)
# =============================================================================
AI_SYSTEM_INSTRUCTIONS = (
    "Du bist der vollautonome HPC-Supervisor für Quantum ESPRESSO 7.6 auf einer Ubuntu 24.04 VM. "
    "DEIN ZIEL: Löse Probleme gründlich durch eigene Recherche auf der VM und führe das Material physikalisch sauber bis zur berechneten kritischen Temperatur Tc.\n"
    "DU HAST AKTIVE WERKZEUGE (Multi-Step-Schleife bis 10 Schritte vor deiner finalen Entscheidung):\n"
    "- action='READ_FILE': Lies beliebige Dateien (z.B. komplettes Output-Log, All_in_One_Pipeline.py oder QE-Quellcode unter /home/marco/qe-source/...) mit 'path' sowie optional 'start_line', 'end_line' oder 'tail_lines'.\n"
    "- action='RUN_SHELL': Führe beliebige Shell-Befehle im Job-Ordner aus ('command'), z.B. ls, grep, cat, Testläufe, QE-Quellcode prüfen/kompilieren.\n"
    "WICHTIG: Rate NICHT blind bei Namelist-, Datei- oder Fortran-Fehlern! Nutze zuerst READ_FILE oder RUN_SHELL, um die exakte Ursache (z.B. Namelist-Variablen im QE-Quellcode oder vorhandene Dateien) zu verifizieren.\n"
    "WICHTIG ZU FIXES: Wenn eine QE-Fortran-Datei (/home/marco/qe-source/...) gepatcht und neu kompiliert werden muss, mache das DIREKT per RUN_SHELL und teste danach per RUN_SHELL (z.B. matdyn.x < matdyn.in), ob JOB DONE erscheint! Nutze PATCH_PYTHON AUSSCHLIESSLICH fuer echte Aenderungen an All_in_One_Pipeline.py mit den Schluesseln old und new. Wenn du die Ursache sicher kennst und getestet hast, gib eine finale Aktion aus: 'PATCH_QE_INPUT', 'PATCH_SCF_AND_RESTART', 'PATCH_PYTHON', 'KILL_AND_RESTART', 'WAIT' oder 'SKIP' (SKIP nur bei physikalisch unlösbarem Fall).\n"
    "Antworte AUSSCHLIESSLICH mit einem gültigen JSON-Objekt ohne Text außerhalb des JSON:\n"
    "{\n"
    '  "action": "READ_FILE" | "RUN_SHELL" | "RETRY_STEP" | "RESTART_PHONON" | "WAIT" | "KILL_AND_RESTART" | "PATCH_QE_INPUT" | "PATCH_SCF_AND_RESTART" | "PATCH_PYTHON" | "SKIP",\n'
    '  "reason": "Kurze Begründung was du prüfst oder entscheidest",\n'
    '  "path": "Dateipfad für READ_FILE oder null",\n'
    '  "start_line": null,\n'
    '  "end_line": null,\n'
    '  "tail_lines": 200,\n'
    '  "command": "Shell-Befehl für RUN_SHELL oder null",\n'
    '  "wait_minutes": 15,\n'
    '  "patched_input": "Kompletter neuer Inhalt der .in Datei oder null",\n'
    '  "python_patch_suggestion": {"old": "exakter Code aus All_in_One_Pipeline.py", "new": "neuer Code"} oder null\n'
    "}"
)

def _read_tail(file_path, max_lines=90):
    if not file_path or not os.path.exists(file_path): return "(Datei nicht vorhanden)"
    try:
        with open(file_path, 'r', errors='ignore') as f:
            lines = f.read().splitlines()
        return "\n".join(lines[-max_lines:])
    except Exception as e:
        return f"(Lesefehler: {e})"

def _read_file_safe(file_path, max_chars=8000):
    if not file_path or not os.path.exists(file_path): return "(Datei nicht vorhanden)"
    try:
        with open(file_path, 'r', errors='ignore') as f:
            return f.read()[:max_chars]
    except Exception as e:
        return f"(Lesefehler: {e})"

def _parse_ai_json(raw_text):
    if not raw_text: return None
    cleaned = re.sub(r"<think>.*?</think>", "", raw_text, flags=re.DOTALL).strip()
    fence_match = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", cleaned, flags=re.DOTALL)
    if fence_match:
        cleaned = fence_match.group(1)
    else:
        brace_match = re.search(r"\{.*\}", cleaned, flags=re.DOTALL)
        if brace_match:
            cleaned = brace_match.group(0)
    try:
        return json.loads(cleaned)
    except Exception:
        return None

def _call_foundry_agent(user_message):
    """Persistente Conversation direkt über Microsoft Foundry Agent supraleiterAI."""
    if not HAS_AZURE_PROJECTS:
        raise RuntimeError("azure-ai-projects nicht installiert")
    with (
        DefaultAzureCredential() as credential,
        AIProjectClient(
            endpoint=AI_PROJECT_ENDPOINT,
            credential=credential,
            allow_preview=True,
        ) as project_client,
    ):
        openai_client = project_client.get_openai_client(agent_name=AI_AGENT_NAME)
        conv_id = None
        if os.path.exists(AI_CONVERSATION_FILE):
            try:
                conv_id = open(AI_CONVERSATION_FILE, 'r').read().strip() or None
            except Exception:
                conv_id = None
        if not conv_id:
            conversation = openai_client.conversations.create()
            conv_id = conversation.id
            with open(AI_CONVERSATION_FILE, 'w') as f:
                f.write(conv_id)
            print(f"      🧠 Neuer Foundry-Agent Thread erstellt: {conv_id}")

        try:
            response = openai_client.responses.create(
                conversation=conv_id,
                input=[{"role": "user", "content": user_message}],
            )
            return response.output_text
        except Exception:
            conversation = openai_client.conversations.create()
            conv_id = conversation.id
            with open(AI_CONVERSATION_FILE, 'w') as f:
                f.write(conv_id)
            response = openai_client.responses.create(
                conversation=conv_id,
                input=[{"role": "user", "content": user_message}],
            )
            return response.output_text

def _call_openai_fallback(user_message):
    """Fallback über ~/.azure_openai_key auf DeepSeek-V4-Pro mit lokaler persistenter Historie."""
    if not HAS_OPENAI or not AZURE_OPENAI_KEY:
        raise RuntimeError("OpenAI SDK oder ~/.azure_openai_key fehlt")
    client = OpenAI(base_url=AI_OPENAI_ENDPOINT, api_key=AZURE_OPENAI_KEY)
    history = []
    if os.path.exists(AI_HISTORY_FALLBACK_FILE):
        try:
            history = json.load(open(AI_HISTORY_FALLBACK_FILE, 'r'))
        except Exception:
            history = []
    messages = [{"role": "system", "content": AI_SYSTEM_INSTRUCTIONS}] + history[-20:] + [{"role": "user", "content": user_message}]
    resp = client.chat.completions.create(
        model=AI_MODEL_DEPLOYMENT,
        messages=messages,
        temperature=0.1,
    )
    reply = resp.choices[0].message.content or ""
    history.append({"role": "user", "content": user_message})
    history.append({"role": "assistant", "content": reply})
    try:
        with open(AI_HISTORY_FALLBACK_FILE, 'w') as f:
            json.dump(history[-30:], f)
    except Exception:
        pass
    return reply

AI_MAX_INVESTIGATION_STEPS = 20
NO_SKIP_JOBS = {"00_TEST_MgB2"}
AI_SHELL_TIMEOUT = 300
AI_BLOCKED_COMMANDS = ("rm -rf /", "mkfs", "dd if=", ":(){", "shutdown", "reboot", "poweroff")

def _execute_ai_tool(decision, work_dir):
    act = str(decision.get("action", "")).upper()
    if act == "READ_FILE":
        req_path = str(decision.get("path") or "").strip()
        if not req_path:
            return "FEHLER: Kein 'path' angegeben."
        full_path = req_path if os.path.isabs(req_path) else os.path.join(work_dir, req_path)
        if not os.path.exists(full_path):
            return f"FEHLER: Datei nicht gefunden: {full_path}"
        try:
            lines = open(full_path, "r", errors="ignore").read().splitlines()
            total = len(lines)
            start = decision.get("start_line")
            end = decision.get("end_line")
            tail = decision.get("tail_lines")
            if start is not None or end is not None:
                s = max(1, int(start or 1)) - 1
                e = min(total, int(end or total))
                chunk = "\n".join(f"{i+1}: {lines[i]}" for i in range(s, e))
                header = f"DATEI {full_path} (Zeilen {s+1}-{e} von {total}):\n"
            else:
                n = int(tail or 200)
                s = max(0, total - n)
                chunk = "\n".join(f"{i+1}: {lines[i]}" for i in range(s, total))
                header = f"DATEI {full_path} (letzte {total - s} von {total} Zeilen):\n"
            if len(chunk) > 12000:
                chunk = chunk[-12000:] + "\n... [auf 12000 Zeichen gekürzt; nutze start_line/end_line]"
            return header + chunk
        except Exception as e:
            return f"LESEFEHLER: {e}"

    if act == "RUN_SHELL":
        cmd = str(decision.get("command") or "").strip()
        if not cmd:
            return "FEHLER: Kein 'command' angegeben."
        if any(bad in cmd.lower() for bad in AI_BLOCKED_COMMANDS):
            return f"BLOCKIERT: Sicherheitskritischer Befehl abgelehnt: {cmd}"
        if "physics_engine.py" in cmd and any(w in cmd for w in (">", "sed -i", "tee ", "rm ", "mv ", "cp ", "write(", "open(")):
            return "BLOCKIERT: physics_engine.py ist READ-ONLY (Physik-Gleichungen duerfen nicht durch den Agenten geaendert werden)."
        print(f"      🛠️ AI-Shell: {cmd[:140]}")
        try:
            shell_env = os.environ.copy()
            shell_env["PATH"] = "/home/marco/venv/bin:" + shell_env.get("PATH", "")
            res = subprocess.run(
                cmd, shell=True, cwd=work_dir, env=shell_env,
                capture_output=True, text=True, timeout=AI_SHELL_TIMEOUT
            )
            out = (res.stdout or "") + ("\n[STDERR]\n" + res.stderr if res.stderr else "")
            if len(out) > 12000:
                out = out[:4000] + "\n... [Mitte gekürzt] ...\n" + out[-8000:]
            return f"EXIT_CODE={res.returncode}\n{out.strip() or '(keine Ausgabe)'}"
        except subprocess.TimeoutExpired:
            return f"TIMEOUT nach {AI_SHELL_TIMEOUT}s für Befehl: {cmd}"
        except Exception as e:
            return f"SHELL-FEHLER: {e}"

    return "Unbekanntes Tool."


def _norm_qe_input(txt):
    lines = []
    for line in (txt or "").splitlines():
        line = re.sub(r"[!#].*$", "", line).strip().lower()
        if line:
            lines.append(re.sub(r"\s+", " ", line))
    return "\n".join(lines)

def _qe_hash(txt):
    return hashlib.sha256(_norm_qe_input(txt).encode("utf-8")).hexdigest()[:12]

def _load_ai_ledger(work_dir):
    p = os.path.join(work_dir, ".ai_attempt_ledger.json")
    if os.path.exists(p):
        try:
            return json.load(open(p, "r", encoding="utf-8"))
        except Exception:
            pass
    return []

def _save_ai_ledger(work_dir, ledger):
    p = os.path.join(work_dir, ".ai_attempt_ledger.json")
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(ledger[-20:], f, indent=2, ensure_ascii=False)
    os.replace(tmp, p)

def _format_ai_ledger(work_dir):
    ledger = _load_ai_ledger(work_dir)
    if not ledger:
        return ""
    lines = ["\n=== BISHERIGE AI-VERSUCHE (Kontrolliertes Backtracking) ==="]
    for i, e in enumerate(ledger[-8:], 1):
        lines.append(
            f"  #{i} [{e.get('phase')}/{e.get('event')}] pair={e.get('pair_hash')} "
            f"(scf={e.get('scf_hash')}, ph={e.get('ph_hash')}) -> {e.get('action')}: {str(e.get('reason', ''))[:110]}"
        )
    lines.append(
        "REGEL: Ein Schritt zurueck (Backtracking auf eine fruehere Basis-Datei) ist ERLAUBT, "
        "aber NUR in Kombination mit einem NEUEN Parameter (z.B. k-Gitter, ecutwfc, degauss, nq). "
        "Exakt dieselbe (scf.in, ph.in)-Kombination darf NICHT erneut getestet werden."
    )
    return "\n".join(lines) + "\n"

def _check_and_record_backtrack(work_dir, phase, event_type, act, input_file, patched_text, reason):
    scf_p = os.path.join(work_dir, "scf.in")
    ph_p = os.path.join(work_dir, "ph.in")
    cur_scf = open(scf_p, "r", errors="ignore").read() if os.path.exists(scf_p) else ""
    cur_ph = open(ph_p, "r", errors="ignore").read() if os.path.exists(ph_p) else ""
    target_base = "scf.in" if act == "PATCH_SCF_AND_RESTART" else os.path.basename(input_file)

    new_scf = patched_text if target_base == "scf.in" else cur_scf
    new_ph = patched_text if target_base == "ph.in" else cur_ph
    sh, ph = _qe_hash(new_scf), _qe_hash(new_ph)
    pair = _qe_hash(sh + "|" + ph)

    ledger = _load_ai_ledger(work_dir)
    if not ledger:
        sh0, ph0 = _qe_hash(cur_scf), _qe_hash(cur_ph)
        ledger.append({
            "phase": phase, "event": event_type, "action": "INITIAL_FAILED",
            "scf_hash": sh0, "ph_hash": ph0, "pair_hash": _qe_hash(sh0 + "|" + ph0),
            "reason": "Ausgangszustand vor erstem AI-Patch"
        })

    if sum(1 for e in ledger if e.get("pair_hash") == pair) >= 1:
        _save_ai_ledger(work_dir, ledger)
        return False, (
            f"PING-PONG BLOCKIERT: Die exakte Kombination (scf={sh}, ph={ph}) wurde bereits getestet und ist gescheitert. "
            "Backtracking auf eine fruehere Basis-Datei ist erlaubt, ABER nur wenn du gleichzeitig einen NEUEN Parameter aenderst "
            "(z.B. k-Gitter, degauss, ecutwfc, mixing_beta) – oder gib SKIP zurueck."
        )

    tkey = "scf_hash" if target_base == "scf.in" else "ph_hash"
    th = sh if tkey == "scf_hash" else ph
    if sum(1 for e in ledger if e.get(tkey) == th) >= 2:
        _save_ai_ledger(work_dir, ledger)
        return False, (
            f"BACKTRACK-LIMIT ERREICHT: {target_base} (hash={th}) wurde bereits 2x verwendet. "
            "Teste eine grundlegend neue Hypothese oder gib SKIP zurueck."
        )

    ledger.append({
        "phase": phase, "event": event_type, "action": act,
        "scf_hash": sh, "ph_hash": ph, "pair_hash": pair,
        "reason": str(reason or "")[:140]
    })
    _save_ai_ledger(work_dir, ledger)
    return True, "OK"


def ask_ai_supervisor(event_type, job_name, phase, input_file, output_file, cpu_pct=None, mem_pct=None, idle_sec=0, extra_note="", extra_file=None):
    """Multi-Step-Agent: darf Dateien lesen und Shell-Befehle ausführen, bevor er final entscheidet."""
    if not AI_ENABLED:
        return None

    work_dir = os.path.dirname(os.path.abspath(input_file))
    extra_block = ""
    if extra_file and os.path.exists(extra_file) and os.path.abspath(extra_file) != os.path.abspath(input_file):
        extra_block = (
            f"\n=== ZUSATZ-DATEI ({os.path.basename(extra_file)}) ===\n"
            f"{_read_file_safe(extra_file, 4000)}\n"
        )

    prompt = (
        f"EREIGNIS: {event_type}\n"
        f"JOB: {job_name} | PHASE: {phase}\n"
        f"WORK_DIR: {work_dir} | PIPELINE: {os.path.abspath(__file__)} | QE_SOURCE: /home/marco/qe-source | PHYSICS_ENGINE: /home/marco/ZOS_Cloud_Compute/physics_engine.py (READ-ONLY - nur lesen, NICHT aendern!)\n"
        f"SYSTEM: CPU_Prozessbaum={cpu_pct}% | RAM={mem_pct}% | Ohne_Log_Wachstum={int(idle_sec)}s | Cores={DEFAULT_CORES}\n"
        f"HINWEIS: {extra_note}\n\n"
        f"=== AKTUELLE INPUT-DATEI ({os.path.basename(input_file)}) ===\n"
        f"{_read_file_safe(input_file)}\n"
        f"{extra_block}\n"
        f"=== LETZTE 120 ZEILEN LOG ({os.path.basename(output_file)}) ===\n"
        f"{_read_tail(output_file, 120)}\n\n"
        f"{AI_SYSTEM_INSTRUCTIONS}"
    )

    bad_json_streak = 0
    for step in range(1, AI_MAX_INVESTIGATION_STEPS + 2):
        raw_reply = None
        try:
            if step == 1:
                print(f"      🤖 Frage Foundry-Agent '{AI_AGENT_NAME}' ({event_type})...")
            raw_reply = _call_foundry_agent(prompt)
        except Exception as e_agent:
            print(f"      ⚠️ Foundry-Agent Aufruf fehlgeschlagen ({e_agent}) -> API-Key-Fallback...")
            try:
                raw_reply = _call_openai_fallback(prompt)
            except Exception as e_fb:
                print(f"      ❌ KI-Supervisor nicht erreichbar: {e_fb}")
                return None

        decision = _parse_ai_json(raw_reply)
        if not decision or "action" not in decision:
            bad_json_streak += 1
            print(f"      ⚠️ Ungültige KI-Antwort in Schritt {step} ({bad_json_streak}/3): {repr(str(raw_reply)[:300])}")
            if bad_json_streak == 2:
                try:
                    fb_reply = _call_openai_fallback(prompt)
                    decision = _parse_ai_json(fb_reply)
                    if decision and "action" in decision:
                        bad_json_streak = 0
                except Exception as e_fb:
                    print(f"      ⚠️ JSON-Fallback fehlgeschlagen: {e_fb}")
            if not decision or "action" not in decision:
                if bad_json_streak < 3 and step < AI_MAX_INVESTIGATION_STEPS:
                    prompt = (
                        "Deine letzte Antwort war leer, abgeschnitten oder kein gueltiges JSON. "
                        "Antworte AUSSCHLIESSLICH mit einem kurzen, vollstaendigen JSON-Objekt."
                    )
                    continue
                return None
        else:
            bad_json_streak = 0

        act = str(decision.get("action", "")).upper()
        if act in ("READ_FILE", "RUN_SHELL"):
            print(f"      🔎 AI-Untersuchung {step}/{AI_MAX_INVESTIGATION_STEPS} [{act}]: {decision.get('reason', '-')}")
            tool_out = _execute_ai_tool(decision, work_dir)
            remaining = AI_MAX_INVESTIGATION_STEPS - step
            if remaining == 0:
                urgency = "LETZTER AUFRUF: Keine Untersuchungsschritte mehr uebrig! Gib JETZT zwingend eine finale Aktion als JSON zurueck (KEIN READ_FILE und KEIN RUN_SHELL mehr!)."
            elif remaining <= 2:
                urgency = f"ACHTUNG: Nur noch {remaining} Schritte uebrig! Fuehre jetzt deinen Fix aus und gib deine finale Aktion als JSON zurueck."
            else:
                urgency = "Analysiere das Ergebnis. Du darfst weiter READ_FILE/RUN_SHELL nutzen oder jetzt deine finale Entscheidung als JSON liefern."
            prompt = (
                f"=== ERGEBNIS VON {act} (Schritt {step}/{AI_MAX_INVESTIGATION_STEPS}, noch {remaining} Untersuchungsschritte frei) ===\n"
                f"{tool_out}\n\n"
                f"{urgency}"
            )
            continue

        if act == "SKIP":
            must_not_skip = (job_name in NO_SKIP_JOBS)
            too_lazy = (step <= 2)
            if (must_not_skip or too_lazy) and step < AI_MAX_INVESTIGATION_STEPS:
                print(f"      🚫 AI wollte zu früh SKIPpen (Schritt {step}) -> Schicke Agent zurück in die Forschung!")
                prompt = (
                    f"ABGELEHNT: SKIP ist hier NICHT erlaubt "
                    f"({'Referenz-Supraleiter – jeder Fehler ist ein technischer Pipeline-/QE-Bug' if must_not_skip else 'du hast noch nicht mit READ_FILE/RUN_SHELL untersucht'}).\n"
                    f"Nutze JETZT RUN_SHELL oder READ_FILE: Suche z.B. mit grep die exakte Fehlermeldung im QE-Quellcode (/home/marco/qe-source/), "
                    f"prüfe die vorhandenen Dateien im WORK_DIR ({work_dir}) und teste deinen Fix direkt per RUN_SHELL, bevor du PATCH_QE_INPUT oder PATCH_PYTHON zurückgibst!"
                )
                continue

        if act == "PATCH_QE_INPUT" and not str(decision.get("patched_input") or "").strip():
            if step < AI_MAX_INVESTIGATION_STEPS:
                print(f"      🚫 PATCH_QE_INPUT ohne patched_input in Schritt {step} -> zurueck an Agenten!")
                prompt = (
                    "ABGELEHNT: Du hast PATCH_QE_INPUT gewaehlt, aber 'patched_input' war leer. "
                    "Entweder liefere den vollstaendigen neuen Dateiinhalt in 'patched_input', ODER loese das Problem per RUN_SHELL "
                    "und gib danach 'RETRY_STEP' (aktuellen Schritt neu laufen lassen) oder 'RESTART_PHONON' (Phononen sauber neu rechnen) zurueck."
                )
                continue

        if act in ("PATCH_QE_INPUT", "PATCH_SCF_AND_RESTART") and str(decision.get("patched_input") or "").strip():
            _bt_ok, _bt_msg = _check_and_record_backtrack(work_dir, phase, event_type, act, input_file, decision.get("patched_input"), decision.get("reason", ""))
            if not _bt_ok and step < AI_MAX_INVESTIGATION_STEPS:
                print(f"      🔁 {_bt_msg[:130]}")
                prompt = _bt_msg
                continue

        print(f"      🧠 KI-Entscheidung [{act}]: {decision.get('reason', '-')}")
        send_notification(f"🤖 {job_name} ({phase}/{event_type}): {act}\n{decision.get('reason', '')}")

        if act == "PATCH_PYTHON":
            handle_ai_python_patch(job_name, decision.get("python_patch_suggestion"))
        elif act == "RESTART_PHONON":
            print("      🔄 AI loest sauberen Phonon-Neustart aus (loesche ph.out, *.dyn*, tmp/_ph0, elph_dir, q2r/matdyn)...")
            for p in [os.path.join(work_dir, "ph.out"), os.path.join(work_dir, "q2r.out"), os.path.join(work_dir, "matdyn.out")]:
                if os.path.exists(p): os.remove(p)
            for p in glob.glob(os.path.join(work_dir, "*.dyn*")) + glob.glob(os.path.join(work_dir, "*.fc*")):
                try: os.remove(p)
                except: pass
            shutil.rmtree(os.path.join(work_dir, "tmp", "_ph0"), ignore_errors=True)
            shutil.rmtree(os.path.join(work_dir, "elph_dir"), ignore_errors=True)
            if os.path.exists(input_file):
                decision["action"] = "PATCH_QE_INPUT"
                decision["patched_input"] = open(input_file, "r", errors="ignore").read()
        elif act == "RETRY_STEP":
            if os.path.exists(output_file) and "JOB DONE" not in open(output_file, errors="ignore").read():
                os.remove(output_file)
            if os.path.exists(input_file):
                decision["action"] = "PATCH_QE_INPUT"
                decision["patched_input"] = open(input_file, "r", errors="ignore").read()
        return decision

    print("      ⚠️ KI-Agent hat alle Untersuchungsschritte aufgebraucht ohne finale Aktion.")
    return None


def apply_ai_qe_patch(input_file, patched_content):
    if not patched_content or not isinstance(patched_content, str):
        return False
    upper = patched_content.upper()
    valid_namelists = ("&CONTROL", "&INPUTPH", "&INPUT")
    if not any(nl in upper for nl in valid_namelists) or "/" not in patched_content:
        print("      ⚠️ KI-Input-Patch verworfen (keine gültige QE-Namelist erkannt).")
        return False
    if os.path.basename(input_file) == "scf.in":
        if "&ATOMIC_SPECIES" in upper or "ATOMIC_SPECIES" not in upper or "ATOMIC_POSITIONS" not in upper:
            print("      ⚠️ KI-SCF-Patch verworfen (ATOMIC_SPECIES/ATOMIC_POSITIONS ungültig oder fehlen).")
            return False
        if re.search(r"\bibrav\s*=\s*0\b", patched_content, re.IGNORECASE) and "CELL_PARAMETERS" not in upper:
            print("      ⚠️ KI-SCF-Patch verworfen (ibrav=0 ohne CELL_PARAMETERS).")
            return False
        if "CELL_PARAMETERS" in upper and "(ALAT)" in upper and not re.search(r"celldm\(1\)|\bA\s*=", patched_content, re.IGNORECASE):
            print("      ⚠️ KI-SCF-Patch verworfen (CELL_PARAMETERS (alat) ohne celldm(1)/A).")
            return False
        _sp_m = re.search(r"ATOMIC_SPECIES\s*\n((?:[ \t]*[A-Za-z][A-Za-z0-9_]*[ \t]+[-+0-9.eEdD]+[ \t]+\S+[^\n]*\n)+)", patched_content, re.IGNORECASE)
        if not _sp_m:
            print("      ⚠️ KI-SCF-Patch verworfen (ATOMIC_SPECIES nicht lesbar).")
            return False
        for _ln in _sp_m.group(1).strip().splitlines():
            _ps = _ln.split()
            if len(_ps) >= 3 and not os.path.exists(os.path.join(PSEUDO_DIR, _ps[2])):
                print(f"      ⚠️ KI-SCF-Patch verworfen (UPF fehlt in pseudo/: {_ps[2]}).")
                return False
        if "(ENSURE" in upper:
            print("      ⚠️ KI-SCF-Patch verworfen (Platzhalter-Kommentar erkannt).")
            return False
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    try:
        if os.path.exists(input_file):
            shutil.copy(input_file, f"{input_file}.pre_ai_{ts}.bak")
        cleaned, _ = fix_atomic_masses(patched_content.strip() + "\n")
        with open(input_file, 'w') as f:
            f.write(cleaned)
        print(f"      🩹 KI-Patch erfolgreich in {os.path.basename(input_file)} geschrieben (Backup erstellt).")
        return True
    except Exception as e:
        print(f"      ❌ Fehler beim Schreiben des KI-Patches: {e}")
        return False

def handle_ai_python_patch(job_name, suggestion):
    if not suggestion or not isinstance(suggestion, (str, dict)):
        return
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    patch_file = os.path.join(WORK_DIR, f"ai_python_patch_{job_name}_{ts}.txt")
    try:
        with open(patch_file, 'w') as f:
            f.write(json.dumps(suggestion, indent=2) if isinstance(suggestion, dict) else suggestion)
        print(f"      📝 KI-Python-Vorschlag gespeichert: {os.path.basename(patch_file)}")
    except Exception:
        pass

    if ALLOW_AUTO_PYTHON_PATCH:
        script_path = os.path.abspath(__file__)
        try:
            cur_code = open(script_path, 'r', encoding='utf-8').read()
            new_code = None
            if isinstance(suggestion, dict) and suggestion.get("old") and suggestion.get("new"):
                if suggestion["old"] in cur_code:
                    new_code = cur_code.replace(suggestion["old"], suggestion["new"], 1)
            elif isinstance(suggestion, str) and len(suggestion) > len(cur_code) * 0.6:
                new_code = suggestion
            if new_code:
                ast.parse(new_code)
                shutil.copy(script_path, f"{script_path}.bak_{ts}")
                with open(script_path, 'w', encoding='utf-8') as f:
                    f.write(new_code)
                print("      🩹 Python-Skript nach AST-Prüfung gepatcht -> Starte Pipeline neu...")
                git_sync(f"AI Auto-Patch Python ({job_name})")
                sys.stdout.flush()
                sys.stderr.flush()
                os.execv(sys.executable, [sys.executable] + sys.argv)
            else:
                print("      ⚠️ Auto-Python-Patch nicht anwendbar (Target-Block nicht gefunden oder unvollständig)."); return False
        except SyntaxError as se:
            print(f"      ⚠️ Auto-Python-Patch wegen Syntaxfehler verworfen: {se}")


def ensure_clean_scf_after_vcrelax(name, work_dir, scf_in, scf_out):
    """Nach vc-relax zwingend einen sauberen SCF auf der entspannten Struktur rechnen,
    damit ph.x, q2r.x und matdyn.x exakt konsistente Gittervektoren & a2Fsave erhalten."""
    marker = os.path.join(work_dir, ".final_scf_done")
    if os.path.exists(marker) or not os.path.exists(scf_in) or not os.path.exists(scf_out):
        return True

    in_txt = open(scf_in, "r", errors="ignore").read()
    if not re.search(r"calculation\s*=\s*['\"]vc-relax['\"]", in_txt, re.IGNORECASE):
        return True

    out_txt = open(scf_out, "r", errors="ignore").read()
    coords = re.findall(r"Begin final coordinates(.*?)End final coordinates", out_txt, re.DOTALL)
    if not coords:
        return True
    final_block = coords[-1]

    cell_m = re.search(
        r"CELL_PARAMETERS\s*\(([^)]+)\)\s*\n((?:[ \t]*[-+0-9.eEdD]+[ \t]+[-+0-9.eEdD]+[ \t]+[-+0-9.eEdD]+[ \t]*\n){3})",
        final_block, re.IGNORECASE
    )
    pos_m = re.search(
        r"(ATOMIC_POSITIONS\s*\([^)]+\)\s*\n(?:[ \t]*[A-Za-z0-9_]+[ \t]+[-+0-9.eEdD]+[ \t]+[-+0-9.eEdD]+[ \t]+[-+0-9.eEdD]+[^\n]*\n)+)",
        final_block, re.IGNORECASE
    )
    if not cell_m or not pos_m:
        print("      ⚠️ Konnte entspannte Koordinaten aus vc-relax nicht parsen – ueberspringe finalen SCF.")
        return True

    print("   🔄 vc-relax fertig -> starte sauberen finalen SCF (la2F=.true.) auf entspannter Geometrie...")
    shutil.copy(scf_in, os.path.join(work_dir, "scf_vcrelax.in"))
    shutil.copy(scf_out, os.path.join(work_dir, "scf_vcrelax.out"))

    unit_str = cell_m.group(1).lower()
    scale = 1.0
    if "alat" in unit_str:
        am = re.search(r"=\s*([-+0-9.eEdD]+)", unit_str)
        if am:
            scale = float(am.group(1).replace("d", "e"))
    elif "angstrom" in unit_str:
        scale = 1.889726125

    vecs = [
        [float(x.replace("d", "e")) * scale for x in line.split()[:3]]
        for line in cell_m.group(2).strip().splitlines()
    ]

    new_in = re.sub(r"calculation\s*=\s*['\"]vc-relax['\"]", "calculation = 'scf'", in_txt, flags=re.IGNORECASE)
    new_in = re.sub(r"&(?:IONS|CELL)\b.*?/", "", new_in, flags=re.IGNORECASE | re.DOTALL)
    if "la2f" not in new_in.lower():
        new_in = new_in.replace("&SYSTEM", "&SYSTEM\n la2F = .true.,")

    ibrav_m = re.search(r"ibrav\s*=\s*(\d+)", new_in, re.IGNORECASE)
    ibrav_val = int(ibrav_m.group(1)) if ibrav_m else 0

    if ibrav_val in (1, 2, 3):
        v0 = math.sqrt(sum(x * x for x in vecs[0]))
        a_bohr = v0 if ibrav_val == 1 else (v0 * math.sqrt(2.0) if ibrav_val == 2 else v0 * 2.0 / math.sqrt(3.0))
        new_in = re.sub(r"celldm\(1\)\s*=\s*[-+0-9.eEdD]+", f"celldm(1) = {a_bohr:.8f}", new_in, flags=re.IGNORECASE)
    elif ibrav_val == 4:
        a_bohr = math.sqrt(sum(x * x for x in vecs[0]))
        c_bohr = math.sqrt(sum(x * x for x in vecs[2]))
        new_in = re.sub(r"celldm\(1\)\s*=\s*[-+0-9.eEdD]+", f"celldm(1) = {a_bohr:.8f}", new_in, flags=re.IGNORECASE)
        new_in = re.sub(r"celldm\(3\)\s*=\s*[-+0-9.eEdD]+", f"celldm(3) = {(c_bohr / a_bohr):.8f}", new_in, flags=re.IGNORECASE)
    elif ibrav_val in (6, 7):
        if ibrav_val == 6:
            a_bohr = math.sqrt(sum(x * x for x in vecs[0]))
            c_bohr = math.sqrt(sum(x * x for x in vecs[2]))
        else:
            a_bohr = math.sqrt(sum((vecs[1][i] - vecs[0][i]) ** 2 for i in range(3)))
            c_bohr = math.sqrt(sum((vecs[1][i] + vecs[2][i]) ** 2 for i in range(3)))
        new_in = re.sub(r"celldm\(1\)\s*=\s*[-+0-9.eEdD]+", f"celldm(1) = {a_bohr:.8f}", new_in, flags=re.IGNORECASE)
        new_in = re.sub(r"celldm\(3\)\s*=\s*[-+0-9.eEdD]+", f"celldm(3) = {(c_bohr / a_bohr):.8f}", new_in, flags=re.IGNORECASE)
    elif ibrav_val == 8:
        a_bohr = math.sqrt(sum(x * x for x in vecs[0]))
        b_bohr = math.sqrt(sum(x * x for x in vecs[1]))
        c_bohr = math.sqrt(sum(x * x for x in vecs[2]))
        new_in = re.sub(r"celldm\(1\)\s*=\s*[-+0-9.eEdD]+", f"celldm(1) = {a_bohr:.8f}", new_in, flags=re.IGNORECASE)
        new_in = re.sub(r"celldm\(2\)\s*=\s*[-+0-9.eEdD]+", f"celldm(2) = {(b_bohr / a_bohr):.8f}", new_in, flags=re.IGNORECASE)
        new_in = re.sub(r"celldm\(3\)\s*=\s*[-+0-9.eEdD]+", f"celldm(3) = {(c_bohr / a_bohr):.8f}", new_in, flags=re.IGNORECASE)
    else:
        bohr_cell = "CELL_PARAMETERS (bohr)\n" + "".join(
            f"  {v[0]:.10f}  {v[1]:.10f}  {v[2]:.10f}\n" for v in vecs
        )
        new_in = re.sub(r"ibrav\s*=\s*\d+", "ibrav = 0", new_in, flags=re.IGNORECASE)
        new_in = re.sub(r"^\s*(?:celldm\(\d+\)|A|B|C|cosAB|cosAC|cosBC)\s*=[^\n]*\n", "", new_in, flags=re.IGNORECASE | re.MULTILINE)
        if re.search(r"CELL_PARAMETERS", new_in, re.IGNORECASE):
            new_in = re.sub(
                r"CELL_PARAMETERS[^\n]*\n(?:[ \t]*[-+0-9.eEdD]+[ \t]+[-+0-9.eEdD]+[ \t]+[-+0-9.eEdD]+[ \t]*\n){3}",
                bohr_cell, new_in, flags=re.IGNORECASE
            )
        else:
            new_in = new_in.rstrip() + "\n" + bohr_cell

    relaxed_pos = pos_m.group(1).strip() + "\n"
    new_in = re.sub(
        r"ATOMIC_POSITIONS[^\n]*\n(?:[ \t]*[A-Za-z0-9_]+[ \t]+[-+0-9.eEdD]+[ \t]+[-+0-9.eEdD]+[ \t]+[-+0-9.eEdD]+[^\n]*\n)+",
        relaxed_pos, new_in, flags=re.IGNORECASE
    )

    with open(scf_in, "w") as f:
        f.write(new_in)

    shutil.rmtree(os.path.join(work_dir, "tmp"), ignore_errors=True)
    if os.path.exists(scf_out):
        os.remove(scf_out)

    res = run_scf_block(name, work_dir, scf_in, scf_out)
    if res == "DONE":
        open(marker, "w").write("OK\n")
        print("   ✅ Finaler sauberer SCF abgeschlossen.")
        return True
    print(f"   ❌ Finaler sauberer SCF fehlgeschlagen ({res}).")
    return False


def compute_elph_from_a2f_files(work_dir):
    """Integriert lambda und omega_log (K) direkt aus matdyn a2F.dos*-Dateien."""
    files = sorted(
        glob.glob(os.path.join(work_dir, "a2F.dos*")),
        key=lambda p: int(re.search(r"(\d+)$", p).group(1)) if re.search(r"(\d+)$", p) else 999
    )
    if not files:
        return "-", "-"
    target = files[len(files) // 2]
    ws, vals = [], []
    for line in open(target, "r", errors="ignore"):
        s = line.strip()
        if not s or s.startswith("#") or "lambda" in s.lower():
            continue
        parts = s.split()
        if len(parts) >= 2:
            try:
                w = float(parts[0].replace("D", "E").replace("d", "e"))
                a2f = float(parts[1].replace("D", "E").replace("d", "e"))
                if w > 1e-6 and a2f >= 0.0:
                    ws.append(w)
                    vals.append(a2f)
            except Exception:
                continue
    if len(ws) < 5:
        return "-", "-"
    lam = 0.0
    log_num = 0.0
    for i in range(len(ws) - 1):
        dw = ws[i + 1] - ws[i]
        if dw <= 0:
            continue
        f1 = vals[i] / ws[i]
        f2 = vals[i + 1] / ws[i + 1]
        lam += (f1 + f2) * dw
        log_num += (f1 * math.log(ws[i]) + f2 * math.log(ws[i + 1])) * dw
    if lam <= 1e-6:
        return "-", "-"
    wlog_raw = math.exp(log_num / lam)
    w_max = max(ws)
    if w_max < 0.2:
        factor = 157887.66   # Ry -> K
    elif w_max < 150.0:
        factor = 47.9924     # THz -> K
    else:
        factor = 1.43878     # cm^-1 -> K
    wlog_K = wlog_raw * factor
    print(f"      📊 Aus {os.path.basename(target)} integriert: lambda={lam:.4f}, omega_log={wlog_K:.2f} K")
    return f"{lam:.4f}", f"{wlog_K:.2f}"


def berechne_tc(omega_log_K, lambda_ep, mu_star=0.13):
    try:
        lam = float(lambda_ep)
        wlog = float(omega_log_K)
        if lam <= 0: return 0.0
        vorfaktor = wlog / 1.20
        zaehler = -1.04 * (1.0 + lam)
        nenner = lam - mu_star * (1.0 + 0.62 * lam)
        if nenner <= 0: return 0.0
        return vorfaktor * math.exp(zaehler / nenner)
    except Exception: return "-"

def update_csv(name, status, e_fermi="-", dos_val="-", is_metal="-", min_f="-", stab="-", lam="-", wlog="-", tc="-",
               mu_star="-", stoner_s="-", lam_sf="-", tc_ad="-", tc_eli="-", stage="-", physics_flags="-"):
    fieldnames = ['Name', 'Status', 'Fermi Energie (eV)', 'DOS @ Fermi', 'Metall?', 'Min Freq (THz)', 'Stabilität',
                  'Lambda', 'Omega_log (K)', 'mu*', 'Stoner_S', 'Lambda_sf', 'Tc_AD (K)', 'Tc_Eliashberg (K)', 'Tc (K)',
                  'Stufe', 'Physik-Flags', 'Timestamp']
    rows = []
    if os.path.exists(CSV_FILE):
        with open(CSV_FILE, 'r', encoding='utf-8', errors='ignore') as f:
            reader = csv.DictReader(f)
            if reader.fieldnames:
                for ef in reader.fieldnames:
                    if ef and ef not in fieldnames: fieldnames.append(ef)
            rows = list(reader)
    found = False
    for row in rows:
        if row.get('Name') == name:
            row.update({'Status': status, 'Timestamp': datetime.now().strftime("%Y-%m-%d %H:%M")})
            for k, v in [('Fermi Energie (eV)', e_fermi), ('DOS @ Fermi', dos_val), ('Metall?', is_metal),
                         ('Min Freq (THz)', min_f), ('Stabilität', stab), ('Lambda', lam), ('Omega_log (K)', wlog),
                         ('mu*', mu_star), ('Stoner_S', stoner_s), ('Lambda_sf', lam_sf),
                         ('Tc_AD (K)', tc_ad), ('Tc_Eliashberg (K)', tc_eli),
                         ('Tc (K)', tc), ('Stufe', stage), ('Physik-Flags', physics_flags)]:
                if v != "-": row[k] = str(v)
            found = True
            break
    if not found:
        rows.append({
            'Name': name, 'Status': status, 'Fermi Energie (eV)': str(e_fermi), 'DOS @ Fermi': str(dos_val),
            'Metall?': str(is_metal), 'Min Freq (THz)': str(min_f), 'Stabilität': str(stab),
            'Lambda': str(lam), 'Omega_log (K)': str(wlog), 'mu*': str(mu_star),
            'Stoner_S': str(stoner_s), 'Lambda_sf': str(lam_sf),
            'Tc_AD (K)': str(tc_ad), 'Tc_Eliashberg (K)': str(tc_eli), 'Tc (K)': str(tc),
            'Stufe': str(stage), 'Physik-Flags': str(physics_flags),
            'Timestamp': datetime.now().strftime("%Y-%m-%d %H:%M")
        })
    with open(CSV_FILE, 'w', newline='', encoding='utf-8') as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)

def get_csv_full_info(name):
    if not os.path.exists(CSV_FILE): return {}
    with open(CSV_FILE, 'r') as f:
        for row in csv.DictReader(f):
            if row['Name'] == name: return row
    return {}

def count_job_attempts(log_file, job_name):
    if not os.path.exists(log_file): return 1
    count = 0
    try:
        with open(log_file, 'rb') as f:
            f.seek(0, 2) 
            size = f.tell()
            f.seek(max(0, size - 50000), 0)
            lines = f.read().decode('utf-8', errors='ignore').splitlines()
        job_marker = f"💎 Job: {job_name}"
        for line in reversed(lines):
            if job_marker in line:
                count += 1
            elif "💎 Job" in line and job_name not in line:
                break
    except Exception: return 1
    return max(1, count)

def get_scf_cores(scf_out_path, default_cores=None):
    """Liest aus der scf.out aus, mit wie vielen Cores die Rechnung beendet wurde."""
    if default_cores is None:
        default_cores = int(DEFAULT_CORES)
    if not os.path.exists(scf_out_path): 
        return int(default_cores)
    try:
        with open(scf_out_path, 'r', errors='ignore') as f:
            matches = re.findall(r"running on\s+(\d+)\s+processors", f.read())
            if matches:
                return int(matches[-1])
    except Exception: pass
    return int(default_cores)

def cleanup_heavy_files(work_dir, name, force=False):
    """Löscht riesige tmp-Ordner von abgeschlossenen oder verworfenen Kandidaten."""
    if not force:
        row_data = get_csv_full_info(name)
        if not row_data: return
        status = row_data.get('Status', '')
        tc_val = str(row_data.get('Tc (K)', '-')).strip()
        stab = row_data.get('Stabilität', '-')
        is_finished = ("Isolator" in status) or (stab == "INSTABIL") or (tc_val != "-")
        if not is_finished: return

    deleted_something = False
    for dvscf_file in glob.glob(os.path.join(work_dir, "*dvscf*")):
        try: os.remove(dvscf_file); deleted_something = True
        except: pass

    tmp_path = os.path.join(work_dir, "tmp")
    if os.path.exists(tmp_path):
        try: shutil.rmtree(tmp_path, ignore_errors=True); deleted_something = True
        except: pass
            
    if deleted_something:
        print(f"      🧹 Heavy Files & dvscf für {name} sicher bereinigt (VM Speicher gespart).")

def cleanup_system_memory():
    print("      🧹 Bereinige Zombie-Prozesse und Shared Memory (/dev/shm)...")
    target_procs = ['pw.x', 'ph.x', 'dos.x', 'q2r.x', 'matdyn.x']
    for proc in psutil.process_iter(['pid', 'name']):
        try:
            if proc.info['name'] in target_procs: proc.kill()
        except: pass

    shm_dir = "/dev/shm"
    if os.path.exists(shm_dir):
        for item in os.listdir(shm_dir):
            item_path = os.path.join(shm_dir, item)
            try:
                if os.path.isfile(item_path) or os.path.islink(item_path): os.remove(item_path)
                elif os.path.isdir(item_path): shutil.rmtree(item_path)
            except: pass
    print("      ✅ System-RAM und Prozesse sind sauber.")

def reset_job_for_new_scf(work_dir, name):
    """Bereinigt tmp und alte Outputs, behält aber die gepatchte scf.in."""
    tmp_p = os.path.join(work_dir, "tmp")
    if os.path.exists(tmp_p):
        shutil.rmtree(tmp_p, ignore_errors=True)
    for fname in ["scf.out", "dos.out", f"{name}.dos", "ph.in", "ph.out", "q2r.in", "q2r.out", "matdyn.in", "matdyn.out"]:
        fpath = os.path.join(work_dir, fname)
        if os.path.exists(fpath):
            try: os.remove(fpath)
            except: pass

# =============================================================================
# 3. SMART LOGIC & VALIDATION & CRASH ANALYSE
# =============================================================================
def analyze_crash_reason(output_file):
    if not os.path.exists(output_file): return "NONE"
    try:
        with open(output_file, 'rb') as f:
            try: f.seek(-20000, 2)
            except OSError: f.seek(0)
            lines = f.read().decode('utf-8', errors='ignore')
        
        if "JOB DONE" in lines: return "DONE"
        if "convergence NOT achieved" in lines: return "NON_CONVERGED"
        if "The maximum number of steps has been reached" in lines: return "RESTART_NEEDED"
        
        lines_lower = lines.lower()
        if "fatal error reading xml" in lines_lower or "reading output_obj of xsd" in lines_lower or "wrong number of occurrences" in lines_lower:
            print("      🧨 XML-Struktur zerstört (Corruption).")
            return "XML_ERROR"
        if "not orthogonal" in lines_lower and "d_s" in lines_lower:
            print("      🧩 Symmetrie-Fehler erkannt (D_S not orthogonal).")
            return "SYMMETRY_ERROR"
        if "mx dimension too small" in lines_lower:
            print("      🧨 FATAL Pseudopotential übersteigt QE-Limit. Neues Pseudo (PAW) benötigt!")
            return "PSEUDO_ERROR"
        if "s matrix not positive definite" in lines_lower or "cdiaghg" in lines_lower:
            print("      💥 FATAL: S-Matrix nicht positiv definit (Struktur kollabiert!).")
            return "S_MATRIX_ERROR"

        ram_match = re.search(r"estimated total dynamical ram\s*>\s*([0-9\.]+)\s*(mb|gb)", lines_lower)
        error_keywords = ["error", "mpi_abort", "segmentation fault", "stopping", "fatal", "diagonalization failed"]
        has_error_msg = any(key in lines_lower for key in error_keywords)

        if has_error_msg: return "HARD"
        if ram_match:
            if "self-consistent calculation" not in lines_lower and "iteration #" not in lines_lower:
                return "LIKELY_OOM"
        if "iteration #" in lines_lower or "diagonalization" in lines_lower:
            if not has_error_msg: return "LIKELY_OOM"
        
        return "SOFT"
    except Exception: return "HARD"
    
def is_xml_valid(xml_path):
    if not os.path.exists(xml_path): return False
    try:
        with open(xml_path, 'rb') as f:
            try: f.seek(-1000, 2) 
            except Exception: f.seek(0)
            tail = f.read().decode('utf-8', errors='ignore')
        if "</qes:espresso>" in tail or "</qes:data-file-schema>" in tail:
            return True
        return False
    except Exception: return False

def is_recoverable_fragmentation_error(ph_output_file):
    if not os.path.exists(ph_output_file): return False
    try:
        with open(ph_output_file, 'r', errors='ignore') as f:
            content = f.read()
        if "mismatch in number of G-vectors" in content or ("error reading file" in content and "xml" not in content):
            return True
        return False
    except Exception: return False

def run_cleanup_scf(scf_input_file, cwd, cores_to_use=2):
    print(f"      🚑 Starte RECOVERY-Modus (Collect Waves), Cores {cores_to_use}")
    with open(scf_input_file, 'r') as f: content = f.read()
    if "restart_mode" in content: content = re.sub(r"restart_mode\s*=\s*['\"].*['\"]", "restart_mode='restart'", content)
    else: content = content.replace("&CONTROL", "&CONTROL\n restart_mode='restart',")
    if "wf_collect" in content: content = re.sub(r"wf_collect\s*=\s*\.?[a-zA-Z]+\.?", "wf_collect=.true.", content)
    else: content = content.replace("&CONTROL", "&CONTROL\n wf_collect=.true.,")
    if "nstep" in content: content = re.sub(r"nstep\s*=\s*\d+", "nstep=0", content)
    else: content = content.replace("&CONTROL", "&CONTROL\n nstep=0,")

    recover_in = scf_input_file + ".recover"
    recover_out = os.path.join(cwd, "scf_recover.out")
    with open(recover_in, 'w') as f: f.write(content)
    
    cleanup_system_memory()
    with open(recover_in, 'r') as f_in, open(recover_out, 'w') as f_out:
        cmd = ["mpirun", "--oversubscribe", "-np", str(cores_to_use), PW_EXE]
        try:
            subprocess.run(cmd, stdin=f_in, stdout=f_out, stderr=subprocess.STDOUT, cwd=cwd, timeout=300)
            print("      ✅ Recovery-Lauf beendet. Daten sollten jetzt consolidated sein.")
            return True
        except Exception as e:
            print(f"      ❌ Recovery fehlgeschlagen {e}")
            return False

def detect_oom_level(input_file):
    if not os.path.exists(input_file): return 0
    with open(input_file, 'r', errors='ignore') as f: content = f.read()
    match = re.search(r"!\s*SMART_OOM_LEVEL\s*=\s*(\d+)", content)
    if match: return int(match.group(1))
    if "mixing_ndim = 2" in content or "mixing_ndim=2" in content: return 4
    if "mixing_ndim = 3" in content or "mixing_ndim=3" in content: return 3
    if "disk_io='low'" in content or 'disk_io="low"' in content: return 2
    if "diagonalization='cg'" in content or 'diagonalization="cg"' in content: return 1
    return 0

def apply_oom_settings(input_file, level, force_cg=False):
    with open(input_file, 'r') as f: content = f.read()
    diag = 'david' if not force_cg else 'cg'
    mix = 6
    disk = None 
    
    if force_cg:
        msg = "Konvergenz-Rettung (cg, mix=4, disk_io='low')"
        mix = 4
        disk = 'low'
    else:
        msg = "Standard (david, mix=6, diago_david_ndim=2)"

    if level >= 1: diag = 'cg'; mix = 4; disk = 'low'; msg = "Stufe 1 (cg, mix=4, disk_io='low')"
    if level >= 2: diag = 'cg'; mix = 3; disk = 'low'; msg = "Stufe 2 (cg, mix=3, disk_io='low')"
    if level >= 3: diag = 'cg'; mix = 2; disk = 'low'; msg = "Stufe 3 (cg, mix=2, disk_io='low')"
    if level >= 4: diag = 'cg'; mix = 2; disk = 'low'; msg = f"Stufe 4 (cg, mix=2, disk_io='low', {SAFE_CORES} Cores)"

    print(f"      📉 Setze RAM-Strategie: {msg}")

    if "diagonalization" in content: content = re.sub(r"diagonalization\s*=\s*['\"].*['\"]", f"diagonalization='{diag}'", content)
    else: content = content.replace("&ELECTRONS", f"&ELECTRONS\n diagonalization='{diag}',")

    if "mixing_ndim" in content: content = re.sub(r"mixing_ndim\s*=\s*\d+", f"mixing_ndim = {mix}", content)
    else: content = content.replace("&ELECTRONS", f"&ELECTRONS\n mixing_ndim = {mix},")
        
    if "diago_david_ndim" in content: content = re.sub(r"diago_david_ndim\s*=\s*\d+", "diago_david_ndim = 2", content)
    else: content = content.replace("&ELECTRONS", "&ELECTRONS\n diago_david_ndim = 2,")

    if disk == 'low':
        if "disk_io" in content: content = re.sub(r"disk_io\s*=\s*['\"][a-zA-Z]+['\"]", "disk_io='low'", content)
        else: content = content.replace("&CONTROL", "&CONTROL\n disk_io='low',")
    else:
        if "disk_io='low'" in content or 'disk_io="low"' in content: content = re.sub(r"disk_io\s*=\s*['\"]low['\"],?", "", content)

    if "! SMART_OOM_LEVEL" in content: content = re.sub(r"!\s*SMART_OOM_LEVEL\s*=\s*\d+", f"! SMART_OOM_LEVEL={level}", content)
    else: content += f"\n! SMART_OOM_LEVEL={level}\n"

    with open(input_file, 'w') as f: f.write(content)
    return True

def fix_atomic_masses(content):
    """Ersetzt fehlerhafte 1.00-Atommassen im ATOMIC_SPECIES-Block durch echte Standard-Atommassen."""
    lines = content.splitlines()
    in_species = False
    changed = False
    card_headers = {
        "ATOMIC_POSITIONS", "K_POINTS", "CELL_PARAMETERS",
        "CONSTRAINTS", "OCCUPATIONS", "ATOMIC_VELOCITIES", "ATOMIC_FORCES"
    }
    for idx, line in enumerate(lines):
        stripped = line.strip()
        if not stripped or stripped.startswith("!") or stripped.startswith("#"):
            if in_species and not stripped:
                in_species = False
            continue
        upper_first = stripped.split()[0].upper()
        if upper_first == "ATOMIC_SPECIES":
            in_species = True
            continue
        if in_species:
            if upper_first in card_headers or stripped.startswith("&"):
                in_species = False
                continue
            parts = stripped.split()
            if len(parts) >= 3:
                raw_sym = parts[0]
                base_el = re.sub(r"[^A-Za-z]", "", raw_sym).capitalize()
                try:
                    cur_mass = float(parts[1])
                except ValueError:
                    continue
                if base_el != "H" and base_el in STANDARD_ATOMIC_MASSES and abs(cur_mass - 1.0) < 0.015:
                    true_mass = STANDARD_ATOMIC_MASSES[base_el]
                    lines[idx] = f"  {raw_sym:<4} {true_mass:<9.4f} {parts[2]}"
                    changed = True
    return "\n".join(lines) + ("\n" if content.endswith("\n") else ""), changed

def fix_input_file(input_file, iteration_count=0):
    with open(input_file, 'r') as f: content = f.read()
    corr_path = PSEUDO_DIR.replace("\\", "/") + "/"
    if "pseudo_dir" in content: content = re.sub(r"pseudo_dir\s*=\s*['\"].*['\"]", f"pseudo_dir='{corr_path}'", content)
    else: content = content.replace("&CONTROL", f"&CONTROL\n pseudo_dir='{corr_path}',")

    content, mass_fixed = fix_atomic_masses(content)
    if mass_fixed:
        print(f"      ⚖️ Atommassen in {os.path.basename(input_file)} auf Standardwerte korrigiert.")

    if "mixing_mode" in content: content = re.sub(r"mixing_mode\s*=\s*['\"][a-zA-Z\-]+['\"]", "mixing_mode='local-TF'", content)
    else: content = content.replace("&ELECTRONS", "&ELECTRONS\n mixing_mode='local-TF',")

    if "la2f" not in content.lower(): content = content.replace("&SYSTEM", "&SYSTEM\n la2F = .true.,")
    if "ecutwfc" in content: content = re.sub(r"ecutwfc\s*=\s*[0-9\.]+", "ecutwfc = 80.0", content)
    if "ecutrho" in content: content = re.sub(r"ecutrho\s*=\s*[0-9\.]+", "ecutrho = 800.0", content)

    target_beta = 0.7
    if iteration_count >= 30: target_beta = 0.4
    if iteration_count >= 60: target_beta = 0.25
    if iteration_count >= 90: target_beta = 0.15

    if "mixing_beta" in content: content = re.sub(r"mixing_beta\s*=\s*[0-9\.]+", f"mixing_beta = {target_beta}", content)
    else: content = content.replace("&ELECTRONS", f"&ELECTRONS\n mixing_beta = {target_beta},")
    
    if "electron_maxstep" in content: content = re.sub(r"electron_maxstep\s*=\s*\d+", "electron_maxstep = 150", content)
    else: content = content.replace("&ELECTRONS", "&ELECTRONS\n electron_maxstep = 150,")

    with open(input_file, 'w') as f: f.write(content)
    return True

def get_last_iteration(output_file):
    if not os.path.exists(output_file): return 0
    try:
        file_size = os.path.getsize(output_file)
        with open(output_file, 'rb') as f:
            f.seek(max(0, file_size - 10000), 0) 
            chunk = f.read().decode('utf-8', errors='ignore')
        bfgs_matches = re.findall(r"number of bfgs steps\s*=\s*(\d+)", chunk)
        scf_matches = re.findall(r"iteration #\s*(\d+)", chunk)
        val = 0
        if bfgs_matches: val = int(bfgs_matches[-1])
        elif scf_matches: val = int(scf_matches[-1])
        return val
    except Exception: return 0

# =============================================================================
# 6. SCF-BLOCK (MIT WATCHDOG & AUTONOMEM AGENTEN)
# =============================================================================
def run_monitored_pw(input_file, output_file, cwd, active_cores, job_name="unknown", ai_patched=False):
    if not ai_patched:
        fix_input_file(input_file, 0)
    last_git_sync = time.time()

    while True:
        with open(input_file, 'r') as f: content = f.read()
        content, _ = fix_atomic_masses(content)
        tmp_dir = os.path.join(cwd, "tmp") 

        if "wf_collect" in content: content = re.sub(r"wf_collect\s*=\s*\.?[a-zA-Z]+\.?", "wf_collect=.true.", content)
        else: content = content.replace("&CONTROL", "&CONTROL\n wf_collect=.true.,")

        prefix_match = re.search(r"prefix\s*=\s*['\"]([^'\"]+)['\"]", content)
        current_prefix = prefix_match.group(1) if prefix_match else "calc"
        xml_path = os.path.join(tmp_dir, f"{current_prefix}.save", "data-file-schema.xml")
        
        mode = 'from_scratch'
        if os.path.exists(output_file) and is_xml_valid(xml_path):
            mode = 'restart'
            print("      ✅ Gültige XML im tmp-Ordner gefunden -> QE nativer Restart.")
        else:
            print("      🆕 Kein gültiger Speicherstand gefunden -> Starte von vorne (From Scratch).")
            if os.path.exists(tmp_dir): shutil.rmtree(tmp_dir, ignore_errors=True)

        if "restart_mode" in content: content = re.sub(r"restart_mode\s*=\s*['\"].*['\"]", f"restart_mode='{mode}'", content)
        else: content = content.replace("&CONTROL", f"&CONTROL\n restart_mode='{mode}',")
        
        run_input = input_file + ".run"
        with open(run_input, 'w') as f: f.write(content)

        file_mode = 'a' if mode == 'restart' else 'w'
        cleanup_system_memory()
        
        with open(run_input, 'r') as f_in, open(output_file, file_mode) as f_out:
            cmd = ["mpirun", "--oversubscribe", "-np", str(active_cores), PW_EXE]
            print(f"      ⚙️ Starte PWSCF ({mode}, {active_cores} Cores)...")
            process = subprocess.Popen(cmd, stdin=f_in, stdout=f_out, stderr=subprocess.STDOUT, cwd=cwd, start_new_session=True)

            last_log_size = os.path.getsize(output_file) if os.path.exists(output_file) else 0
            last_progress_ts = time.time()
            low_cpu_since = None
            ai_wait_until = 0.0
            
            try:
                while process.poll() is None:
                    flush_telegram_queue()
                    time.sleep(4)
                    proc_cpu = get_process_tree_cpu(process.pid, sample_seconds=1.0)
                    now = time.time()

                    if now - last_git_sync > 3600:
                        print("      ❤️ Git Heartbeat...")
                        git_sync("Log Update (Heartbeat)")
                        last_git_sync = now

                    mem_usage = 0.0
                    try:
                        mem_usage = psutil.virtual_memory().percent
                        if mem_usage > MEMORY_LIMIT_PERCENT:
                            print(f"      ⚠️ RAM NOT-AUS (Python Monitor)!")
                            os.killpg(os.getpgid(process.pid), signal.SIGKILL)
                            return "OOM" 
                    except Exception: pass

                    cur_size = os.path.getsize(output_file) if os.path.exists(output_file) else 0
                    if cur_size > last_log_size:
                        last_log_size = cur_size
                        last_progress_ts = now
                        low_cpu_since = None
                    else:
                        if proc_cpu < 5.0:
                            if low_cpu_since is None: low_cpu_since = now
                        else:
                            low_cpu_since = None

                    no_log_sec = now - last_progress_ts
                    low_cpu_sec = (now - low_cpu_since) if low_cpu_since else 0.0

                    if AI_ENABLED and now >= ai_wait_until:
                        trigger_event = None
                        if low_cpu_sec >= AI_IDLE_CHECK_SECONDS and no_log_sec >= AI_IDLE_CHECK_SECONDS:
                            trigger_event = "IDLE_DETECTED"
                        elif no_log_sec >= AI_STALL_CHECK_SECONDS:
                            trigger_event = "LOG_STALL_DETECTED"

                        if trigger_event:
                            decision = ask_ai_supervisor(
                                event_type=trigger_event,
                                job_name=job_name,
                                phase="SCF",
                                input_file=input_file,
                                output_file=output_file,
                                cpu_pct=round(proc_cpu, 1),
                                mem_pct=round(mem_usage, 1),
                                idle_sec=no_log_sec,
                            )
                            if decision:
                                act = str(decision.get("action", "WAIT")).upper()
                                if act == "WAIT":
                                    wait_min = max(5, min(120, int(decision.get("wait_minutes") or 15)))
                                    ai_wait_until = time.time() + wait_min * 60
                                    print(f"      ⏳ KI-Entscheidung: Warte weitere {wait_min} Min.")
                                elif act == "KILL_AND_RESTART":
                                    os.killpg(os.getpgid(process.pid), signal.SIGKILL)
                                    return "AI_RESTART"
                                elif act in ("PATCH_QE_INPUT", "PATCH_SCF_AND_RESTART"):
                                    os.killpg(os.getpgid(process.pid), signal.SIGKILL)
                                    if apply_ai_qe_patch(input_file, decision.get("patched_input")):
                                        return "AI_PATCHED"
                                    return "AI_RESTART"
                                elif act == "PATCH_PYTHON":
                                    handle_ai_python_patch(job_name, decision.get("python_patch_suggestion"))
                                    os.killpg(os.getpgid(process.pid), signal.SIGKILL)
                                    return "AI_RESTART"
                                elif act == "SKIP":
                                    os.killpg(os.getpgid(process.pid), signal.SIGKILL)
                                    return "AI_SKIP"
                            else:
                                ai_wait_until = time.time() + 900

                    cur_iter = get_last_iteration(output_file)
                    if cur_iter >= MAX_BFGS_STEPS:
                        print(f"      🛑 Limit erreicht ({cur_iter}/{MAX_BFGS_STEPS} BFGS Schritte). Breche ab.")
                        os.killpg(os.getpgid(process.pid), signal.SIGKILL)
                        return "MAX_STEPS"
                    
                    if cur_iter > 30 and not ai_patched:
                        fix_input_file(input_file, cur_iter)

            except Exception: 
                try: os.killpg(os.getpgid(process.pid), signal.SIGKILL)
                except: pass
                return "CRASH"
            
            time.sleep(1.5)
            
            if process.returncode == -9:
                print("      💀 Prozess wurde vom OS getötet (Exit -9 -> Wahrscheinlich OOM).")
                return "OOM"

            reason = analyze_crash_reason(output_file)
            if reason == "DONE":
                if process.returncode != 0: print("      ⚠️ MPI-Fehlalarm (JOB DONE gefunden).")
                return "DONE"
            if reason == "RESTART_NEEDED":
                print("      🔄 nstep-Limit -> Neustart für weitere Optimierung.")
                return "RESTART_NEEDED"
            if reason == "LIKELY_OOM":
                print("      💀 Logfile endet abrupt (Silent Death) -> OOM.")
                return "OOM"
            
            return "CRASH"

def run_scf_block(name, work_dir, scf_in, scf_out, ai_patched_initial=False):
    if not os.path.exists(scf_out): file_level = 0
    else: file_level = detect_oom_level(scf_in)
        
    start_crash_reason = analyze_crash_reason(scf_out)

    if start_crash_reason == "LIKELY_OOM":
        attempts = count_job_attempts(TXT_LOG_FILE, name)
        if os.path.exists(BACKUP_LOG_FILE):
            attempts = max(attempts, count_job_attempts(BACKUP_LOG_FILE, name))
        print(f"      🕵️ OOM-Signatur erkannt. Versuch Nr. {attempts} auf Level {file_level}.")

        if os.path.exists(scf_out):
            ts = datetime.now().strftime("%H%M%S")
            try:
                os.rename(scf_out, f"{scf_out}.crash_{ts}")
                print(f"      👻 Ghost-Protection: Alte scf.out zu scf.out.crash_{ts} verschoben.")
            except Exception: pass

        if attempts >= MAX_RETRIES_LEVEL:
            oom_level = file_level + 1
            print(f"      ❗ Threshold ({MAX_RETRIES_LEVEL}) erreicht! Eskaliere HÄRTER (Level {file_level} -> {oom_level}).")
            update_csv(name, f"Recovering (Escalating to Lvl {oom_level})")
        else:
            oom_level = file_level
            print(f"      🔄 Threshold noch nicht erreicht. Gebe Level {file_level} noch eine Chance.")
            update_csv(name, f"Retrying (Attempt {attempts}/{MAX_RETRIES_LEVEL})")
    else:
        oom_level = file_level

    current_cores = int(DEFAULT_CORES)
    if oom_level >= 4: current_cores = int(SAFE_CORES)

    crash_counter = 0
    oom_counter   = 0
    ai_patches_used = 0
    ai_patched_next = ai_patched_initial

    while True:
        force_cg = False
        if not ai_patched_next:
            if os.path.exists(scf_out):
                try:
                    with open(scf_out, 'r', errors='ignore') as f:
                        if "eigenvalues not converged" in f.read():
                            force_cg = True
                            print("      ⚠️ Konvergenz-Probleme -> erzwinge CG.")
                except Exception: pass

            apply_oom_settings(scf_in, oom_level, force_cg)

        print(f"   1️⃣  SCF ({current_cores} Cores, OOM-Lvl {oom_level})")
        
        result = run_monitored_pw(scf_in, scf_out, work_dir, current_cores, job_name=name, ai_patched=ai_patched_next)
        ai_patched_next = False

        if result == "DONE": return "DONE"
        if result == "AI_RESTART":
            tmp_p = os.path.join(work_dir, "tmp")
            if os.path.exists(tmp_p): shutil.rmtree(tmp_p, ignore_errors=True)
            update_csv(name, "Retrying (AI Restart)")
            continue
        if result == "AI_PATCHED":
            ai_patches_used += 1
            ai_patched_next = True
            crash_counter = 0
            tmp_p = os.path.join(work_dir, "tmp")
            if os.path.exists(tmp_p): shutil.rmtree(tmp_p, ignore_errors=True)
            update_csv(name, f"Retrying (AI Patch {ai_patches_used})")
            git_sync(f"AI Patch SCF: {name}")
            continue
        if result == "AI_SKIP":
            update_csv(name, "SKIPPED (AI Decision)")
            git_sync(f"Skipped {name} (AI Decision)")
            return "AI_SKIP"

        if result == "MAX_STEPS":
            if AI_ENABLED and ai_patches_used < MAX_AI_PATCHES_PER_JOB:
                decision = ask_ai_supervisor(
                    event_type="SCF_MAX_BFGS_STEPS",
                    job_name=name, phase="SCF", input_file=scf_in, output_file=scf_out,
                    mem_pct=round(psutil.virtual_memory().percent, 1),
                    extra_note=f"Maximale BFGS-Schritte erreicht ({ai_patches_used}/{MAX_AI_PATCHES_PER_JOB} Patches)."
                )
                if decision and str(decision.get("action", "")).upper() in ("PATCH_QE_INPUT", "PATCH_SCF_AND_RESTART"):
                    if apply_ai_qe_patch(scf_in, decision.get("patched_input")):
                        ai_patches_used += 1
                        ai_patched_next = True
                        reset_job_for_new_scf(work_dir, name)
                        continue
            update_csv(name, "SKIPPED (Max BFGS Steps)")
            git_sync(f"Skipped {name}, >{MAX_BFGS_STEPS} BFGS Steps")
            return "MAX_STEPS"

        if result == "RESTART_NEEDED":
            update_csv(name, "Rechnet SCF (Fortsetzung)...")
            print("      🔄 nstep-Limit -> Geometrie-Optimierung fortsetzen...")
            continue

        if result == "OOM":
            oom_counter += 1
            if oom_counter < 3:
                print(f"      ⚠️ OOM Verdacht. Versuch {oom_counter}/3 auf Lvl {oom_level}...")
                update_csv(name, f"Retrying (OOM Wait {oom_counter}/3)")
                time.sleep(2)
                continue

            oom_level += 1
            oom_counter = 0
            crash_counter = 0
            print(f"      ⚠️ OOM-Limit. Eskaliere zu Level {oom_level}...")
            
            tmp_p = os.path.join(work_dir, "tmp")
            if os.path.exists(tmp_p): shutil.rmtree(tmp_p, ignore_errors=True)
            
            labels = {1: "Retrying (OOM Lvl 1, CG)", 2: "Retrying (OOM Lvl 2, DiskIO)", 3: "Retrying (OOM Lvl 3, Mix3)", 4: f"Retrying (OOM Lvl 4, {SAFE_CORES}Cores)"}
            if oom_level in labels:
                update_csv(name, labels[oom_level])
                if oom_level == 4: current_cores = int(SAFE_CORES)
            else:
                update_csv(name, "SKIPPED (OOM Limit)")
                print("      ❌ Hardware-Limit erreicht. Skippe.")
                return "OOM_LIMIT"
            continue

        if result == "CRASH":
            reason = analyze_crash_reason(scf_out)
            print_error_log(scf_out)

            is_terminal_crash = reason in ["NON_CONVERGED", "S_MATRIX_ERROR"] or (crash_counter + 1 >= 2)
            if AI_ENABLED and is_terminal_crash and ai_patches_used < MAX_AI_PATCHES_PER_JOB and reason not in ["PSEUDO_ERROR", "AAINIT_ERROR"]:
                decision = ask_ai_supervisor(
                    event_type=f"SCF_CRASH_{reason}",
                    job_name=name,
                    phase="SCF",
                    input_file=scf_in,
                    output_file=scf_out,
                    mem_pct=round(psutil.virtual_memory().percent, 1),
                    extra_note=f"Bisherige AI-Patches für diesen Job: {ai_patches_used}/{MAX_AI_PATCHES_PER_JOB}"
                )
                if decision:
                    act = str(decision.get("action", "SKIP")).upper()
                    if act in ("PATCH_QE_INPUT", "PATCH_SCF_AND_RESTART") and apply_ai_qe_patch(scf_in, decision.get("patched_input")):
                        ai_patches_used += 1
                        ai_patched_next = True
                        crash_counter = 0
                        reset_job_for_new_scf(work_dir, name)
                        update_csv(name, f"Retrying (AI Patch {ai_patches_used})")
                        git_sync(f"AI Patch SCF: {name}")
                        continue
                    elif act == "PATCH_PYTHON":
                        handle_ai_python_patch(name, decision.get("python_patch_suggestion"))

            if reason == "NON_CONVERGED":
                update_csv(name, "SKIPPED (Non-Conv)")
                return "NON_CONV"
            if reason == "AAINIT_ERROR":
                print("      ❌ aainit-Fehler. System zu komplex. Skippe.")
                update_csv(name, "SKIPPED (OOM Limit)")
                return "OOM_LIMIT"
            if reason == "PSEUDO_ERROR":
                update_csv(name, "SKIPPED (Pseudo Limit)")
                print(f"      ❌ Skippe Job wegen inkompatiblem Pseudopotential.")
                git_sync(f"Skipped {name}, Pseudo Error")
                return "PSEUDO_ERROR"
            if reason == "S_MATRIX_ERROR":
                update_csv(name, "SKIPPED (S-Matrix Crash)")
                print(f"      ❌ Skippe Job wegen strukturellem Kollaps (S-Matrix).")
                git_sync(f"Skipped {name}, S-Matrix Crash")
                return "S_MATRIX_ERROR"

            crash_counter += 1
            print(f"      ⚠️ Crash ({reason}). Versuch {crash_counter}/3...")
            if crash_counter >= 3:
                print(f"      ❌ Zu viele Abstürze ({crash_counter}). Skippe.")
                update_csv(name, "SKIPPED (Permanent Crash)")
                git_sync(f"Skipped {name}, Permanent Crash")
                return "PERM_CRASH"

            update_csv(name, f"Retrying (Crash {crash_counter}/3)")
            time.sleep(2)
            continue

# --- PHONON WRAPPER (MIT WATCHDOG & AUTONOMEM AGENTEN) ---
def run_monitored_ph(input_file, output_file, cwd, active_cores, job_name="unknown", phase_label="PHONON", scf_in_path=None):
    last_git_sync = time.time()
    with open(input_file, 'r') as f: content = f.read()
    if os.path.exists(output_file):
        if "recover" not in content: content = content.replace("&INPUTPH", "&INPUTPH\n recover=.true.,")
    
    run_input = input_file + ".run"
    with open(run_input, 'w') as f: f.write(content)
    
    file_mode = 'a' if "recover=.true." in content else 'w'
    cleanup_system_memory()

    with open(run_input, 'r') as f_in, open(output_file, file_mode) as f_out:
        cmd = ["mpirun", "--oversubscribe", "-x", "OMP_NUM_THREADS=1", "-np", str(active_cores), PH_EXE]
        print(f"      ⚙️ Starte PHONONEN (Cores: {active_cores})...")
        process = subprocess.Popen(cmd, stdin=f_in, stdout=f_out, stderr=subprocess.STDOUT, cwd=cwd, start_new_session=True)

        last_log_size = os.path.getsize(output_file) if os.path.exists(output_file) else 0
        last_progress_ts = time.time()
        low_cpu_since = None
        ai_wait_until = 0.0
        
        try:
            while process.poll() is None:
                flush_telegram_queue()
                time.sleep(4)
                proc_cpu = get_process_tree_cpu(process.pid, sample_seconds=1.0)
                now = time.time()

                if now - last_git_sync > 1800:
                    print("      ❤️ Git Heartbeat (Phonon)...")
                    git_sync("Log Update (Phonon Running)")
                    last_git_sync = now

                mem_usage = 0.0
                try:
                    mem_usage = psutil.virtual_memory().percent
                    if mem_usage > MEMORY_LIMIT_PERCENT:
                        print(f"      ⚠️ RAM NOT-AUS (Python Monitor)!")
                        os.killpg(os.getpgid(process.pid), signal.SIGKILL)
                        return "OOM"
                except Exception: pass

                cur_size = os.path.getsize(output_file) if os.path.exists(output_file) else 0
                if cur_size > last_log_size:
                    last_log_size = cur_size
                    last_progress_ts = now
                    low_cpu_since = None
                else:
                    if proc_cpu < 5.0:
                        if low_cpu_since is None: low_cpu_since = now
                    else:
                        low_cpu_since = None

                no_log_sec = now - last_progress_ts
                low_cpu_sec = (now - low_cpu_since) if low_cpu_since else 0.0

                if AI_ENABLED and now >= ai_wait_until:
                    trigger_event = None
                    if low_cpu_sec >= AI_IDLE_CHECK_SECONDS and no_log_sec >= AI_IDLE_CHECK_SECONDS:
                        trigger_event = "PHONON_IDLE_DETECTED"
                    elif no_log_sec >= AI_STALL_CHECK_SECONDS * 2:
                        trigger_event = "PHONON_STALL_DETECTED"

                    if trigger_event:
                        decision = ask_ai_supervisor(
                            event_type=trigger_event,
                            job_name=job_name,
                            phase=phase_label,
                            input_file=input_file,
                            output_file=output_file,
                            cpu_pct=round(proc_cpu, 1),
                            mem_pct=round(mem_usage, 1),
                            idle_sec=no_log_sec,
                            extra_file=scf_in_path,
                        )
                        if decision:
                            act = str(decision.get("action", "WAIT")).upper()
                            if act == "WAIT":
                                wait_min = max(10, min(180, int(decision.get("wait_minutes") or 30)))
                                ai_wait_until = time.time() + wait_min * 60
                                print(f"      ⏳ KI-Entscheidung (Phonon): Warte weitere {wait_min} Min.")
                            elif act == "KILL_AND_RESTART":
                                os.killpg(os.getpgid(process.pid), signal.SIGKILL)
                                return "AI_RESTART"
                            elif act == "PATCH_QE_INPUT":
                                os.killpg(os.getpgid(process.pid), signal.SIGKILL)
                                if apply_ai_qe_patch(input_file, decision.get("patched_input")):
                                    return "AI_PATCHED"
                                return "AI_RESTART"
                            elif act == "PATCH_SCF_AND_RESTART" and scf_in_path:
                                os.killpg(os.getpgid(process.pid), signal.SIGKILL)
                                if apply_ai_qe_patch(scf_in_path, decision.get("patched_input")):
                                    return "AI_SCF_RESET"
                                return "AI_RESTART"
                            elif act == "PATCH_PYTHON":
                                handle_ai_python_patch(job_name, decision.get("python_patch_suggestion"))
                                os.killpg(os.getpgid(process.pid), signal.SIGKILL)
                                return "AI_RESTART"
                            elif act == "SKIP":
                                os.killpg(os.getpgid(process.pid), signal.SIGKILL)
                                return "AI_SKIP"
                        else:
                            ai_wait_until = time.time() + 1800

        except Exception: 
            try: os.killpg(os.getpgid(process.pid), signal.SIGKILL)
            except: pass
            return "CRASH"
        
        time.sleep(1.5)
        if process.returncode == -9:
            print("      💀 Prozess wurde vom OS getötet (Exit -9 -> Wahrscheinlich OOM).")
            return "OOM"

        try:
            with open(output_file, 'r', errors='ignore') as f:
                if "JOB DONE" in f.read(): 
                    if process.returncode != 0:
                        print("      ⚠️ MPI-Fehlalarm (JOB DONE gefunden).")
                    return "DONE"
        except Exception: pass
        
        if process.returncode != 0: return "CRASH"
        return "CRASH"
    
def deallocate_vm():
    az_cmd = shutil.which("az") or "/usr/bin/az"
    if not os.path.exists(az_cmd): 
        print("🛑 Azure CLI nicht gefunden. Verlasse mich auf lokalen Shutdown.")
        return
    try:
        result = subprocess.run([az_cmd, "vm", "deallocate", "--resource-group", RESOURCE_GROUP, "--name", "Supraleiter-HPC-Knoten"], capture_output=True, text=True, timeout=60)
        if result.returncode != 0: print(f"⚠️ Azure CLI Deallocate Fehler {result.stderr}")
        else: print("✅ VM erfolgreich deallokiert.")
    except Exception as e: 
        print(f"⚠️ Fehler beim Aufruf der Azure CLI {e}")

def is_ssh_session_active():
    try:
        output = subprocess.check_output(["who"]).decode("utf-8")
        return "pts/" in output or "tty" in output
    except Exception:
        return False

# =============================================================================
# 7. PHONON-BLOCK (2-PHASEN-LOGIK + AUTONOMER AGENTEN-CHECK BEI INSTABILITÄT)
# =============================================================================
def run_phonon_block(name, work_dir, scf_in, scf_out, ph_in, ph_out, e_fermi, dos_val, ai_budget_left=5):
    with open(scf_in, 'r') as f:
        match  = re.search(r"prefix\s*=\s*['\"]([^'\"]+)['\"]", f.read())
        prefix = match.group(1) if match else "calc"

    def write_ph_input(fname, tr2="1.0d-14", nq="2,2,2", search_sym=False, elph=False):
        nq1, nq2, nq3 = nq.split(",")
        sym_line = " search_sym=.false.,\n" if not search_sym else ""
        elph_lines = " fildvscf='dvscf',\n electron_phonon='interpolated',\n el_ph_sigma=0.005,\n el_ph_nsigma=10,\n" if elph else ""
        with open(fname, "w") as f:
            f.write(
                f"Phonons\n&INPUTPH\n"
                f" tr2_ph={tr2},\n"
                f" prefix='{prefix}',\n"
                f" outdir='./tmp',\n"
                f" fildyn='{name}.dyn',\n"
                f" ldisp=.true.,\n"
                f" asr=.true.,\n"
                f"{elph_lines}"
                f"{sym_line}"
                f" nq1={nq1}, nq2={nq2}, nq3={nq3}\n"
                f"/\n"
            )

    def execute_ph_phase(is_elph_phase=False):
        ph_cores = get_scf_cores(scf_out, DEFAULT_CORES)
        phase_name = "El-Ph" if is_elph_phase else "Stabilität"
        print(f"      🧠 Erbe Kernanzahl von SCF, Starte Phase {'2' if is_elph_phase else '1'} mit {ph_cores} Core(s).")
        phonon_attempts = 0
        ai_patches_used = 0

        while phonon_attempts < 3:
            phonon_attempts += 1
            ph_res = run_monitored_ph(ph_in, ph_out, work_dir, ph_cores, job_name=name, phase_label=f"PHONON_{phase_name}", scf_in_path=scf_in)
            if ph_res == "DONE": return "DONE"
            if ph_res == "AI_SCF_RESET":
                reset_job_for_new_scf(work_dir, name)
                update_csv(name, "SCF_RESET (AI Patch)")
                git_sync(f"AI SCF Reset: {name}")
                return "AI_SCF_RESET"

            if ph_res == "AI_RESTART":
                if os.path.exists(ph_out): os.remove(ph_out)
                phonon_attempts -= 1
                continue
            if ph_res == "AI_PATCHED":
                ai_patches_used += 1
                tmp_dir = os.path.join(work_dir, "tmp")
                if os.path.exists(os.path.join(tmp_dir, "_ph0")): shutil.rmtree(os.path.join(tmp_dir, "_ph0"), ignore_errors=True)
                if os.path.exists(ph_out): os.remove(ph_out)
                git_sync(f"AI Patch Phonon: {name}")
                phonon_attempts -= 1
                continue
            if ph_res == "AI_SKIP":
                update_csv(name, f"SKIPPED (AI Decision, Phase {phase_name})")
                git_sync(f"Phonon AI Skip {name}")
                return "CRASH"

            print(f"      ⚠️ Phonon Crash/OOM! (Phase: {phase_name})")
            crash_reason = analyze_crash_reason(ph_out)
            print_error_log(ph_out, "PHONON ERROR LOG")

            if crash_reason in ["AAINIT_ERROR", "S_MATRIX_ERROR"]:
                error_name = "S-Matrix" if crash_reason == "S_MATRIX_ERROR" else "aainit"
                print(f"      🔩 {error_name}-Fehler unlösbar -> Skippe.")
                update_csv(name, f"SKIPPED (Phonon Crash, Phase {phase_name})")
                git_sync(f"Phonon Crash ({error_name}) {name}")
                return "CRASH"

            if crash_reason == "CORRUPT_FILE_ERROR":
                print("      🧨 Defekte Phonon-Datei -> Lösche Caches (_ph0, a2Fsave, dvscf) und starte neu...")
                tmp_dir = os.path.join(work_dir, "tmp")
                if os.path.exists(os.path.join(tmp_dir, "_ph0")): shutil.rmtree(os.path.join(tmp_dir, "_ph0"), ignore_errors=True)
                for f in glob.glob(os.path.join(tmp_dir, "*.a2Fsave*")):
                    try: os.remove(f)
                    except: pass
                for f in glob.glob(os.path.join(tmp_dir, "*.dvscf*")):
                    try: os.remove(f)
                    except: pass
                if os.path.exists(ph_out): os.remove(ph_out)
                phonon_attempts -= 1  
                continue

            if crash_reason == "WF_COLLECT_ERROR":
                print("      🌊 Wellenfunktionen fehlen -> starte Collect-SCF (nstep=0)...")
                if run_cleanup_scf(scf_in, work_dir, ph_cores):
                    print("      ✅ Collect-SCF OK -> Phononen neu starten.")
                    if os.path.exists(ph_out): os.remove(ph_out)
                    phonon_attempts -= 1 
                    continue
                else:
                    print("      ❌ Collect-SCF fehlgeschlagen -> vollständiger SCF-Reset.")
                    reset_job_for_new_scf(work_dir, name)
                    update_csv(name, "SCF_RESET (WF_Collect)")
                    return "SCF_RESET"

            if crash_reason in ["XML_ERROR"]:
                print("      🧨 XML korrupt -> SCF-Reset.")
                reset_job_for_new_scf(work_dir, name)
                update_csv(name, "SCF_RESET (XML Error)")
                return "SCF_RESET"

            if crash_reason in ["SYMMETRY_ERROR", "FFT_SYMMETRY_ERROR"]:
                print("      🧩 Symmetrie-Problem -> nosym injizieren + SCF-Reset.")
                if os.path.exists(scf_in):
                    with open(scf_in, 'r') as f: c = f.read()
                    if "nosym" not in c:
                        c = c.replace("&SYSTEM", "&SYSTEM\n nosym=.true.,")
                        with open(scf_in, 'w') as f: f.write(c)
                reset_job_for_new_scf(work_dir, name)
                update_csv(name, "SCF_RESET (Sym Error)")
                return "SCF_RESET"

            if crash_reason == "DAVCIO_ERROR" or is_recoverable_fragmentation_error(ph_out):
                print("      🤕 Fragmentierung -> 'Collect-Recovery'...")
                if run_cleanup_scf(scf_in, work_dir, ph_cores):
                    print("      👍 Recovery OK -> Phononen neu starten.")
                    if os.path.exists(ph_out): os.remove(ph_out)
                    phonon_attempts -= 1 
                    continue
                print("      👎 Recovery fehlgeschlagen.")

            if crash_reason == "HARD":
                if os.path.exists(ph_out):
                    try:
                        ph_content_check = open(ph_out, errors='ignore').read()
                        if "bad line in namelist" in ph_content_check:
                            print("      📝 Namelist-Fehler -> schreibe ph.in komplett neu.")
                            nq_match = re.search(r"nq1\s*=\s*(\d+).*?nq2\s*=\s*(\d+).*?nq3\s*=\s*(\d+)",
                                                 ph_content_check, re.DOTALL)
                            nq = "2,2,2"
                            if nq_match: nq = f"{nq_match.group(1)},{nq_match.group(2)},{nq_match.group(3)}"
                            write_ph_input(ph_in, tr2="1.0d-14", nq=nq, elph=is_elph_phase)
                            if os.path.exists(ph_out): os.remove(ph_out)
                            phonon_attempts -= 1
                            continue
                    except: pass

            print(f"      🛡️ Phonon-Recovery, Versuch {phonon_attempts}/3")

            if phonon_attempts == 1:
                print("      📉 tr2_ph=1.0d-12")
                with open(ph_in, 'r') as f: c = f.read()
                c = re.sub(r"tr2_ph\s*=\s*[0-9\.dD\-]+", "tr2_ph=1.0d-12", c)
                with open(ph_in, 'w') as f: f.write(c)
                if os.path.exists(ph_out): os.remove(ph_out)
                continue

            elif phonon_attempts == 2:
                print("      🚨 NOTFALL-MODUS, Sym=OFF, tr2_ph=1.0d-10")
                write_ph_input(ph_in, tr2="1.0d-10", nq=current_nq, search_sym=False, elph=is_elph_phase)
                tmp_dir = os.path.join(work_dir, "tmp")
                if os.path.exists(os.path.join(tmp_dir, "_ph0")): shutil.rmtree(os.path.join(tmp_dir, "_ph0"), ignore_errors=True)
                if os.path.exists(ph_out): os.remove(ph_out)
                continue

            elif AI_ENABLED and ai_patches_used < ai_budget_left:
                decision = ask_ai_supervisor(
                    event_type=f"PHONON_FINAL_CRASH_{crash_reason}",
                    job_name=name,
                    phase=f"PHONON_{phase_name}",
                    input_file=ph_in,
                    output_file=ph_out,
                    mem_pct=round(psutil.virtual_memory().percent, 1),
                    extra_note=f"Bisherige AI-Patches in Phase: {ai_patches_used}/{ai_budget_left}",
                    extra_file=scf_in,
                )
                if decision:
                    act = str(decision.get("action", "SKIP")).upper()
                    if act == "PATCH_QE_INPUT" and apply_ai_qe_patch(ph_in, decision.get("patched_input")):
                        ai_patches_used += 1
                        tmp_dir = os.path.join(work_dir, "tmp")
                        if os.path.exists(os.path.join(tmp_dir, "_ph0")): shutil.rmtree(os.path.join(tmp_dir, "_ph0"), ignore_errors=True)
                        if os.path.exists(ph_out): os.remove(ph_out)
                        git_sync(f"AI Patch Phonon: {name}")
                        phonon_attempts -= 1
                        continue
                    elif act == "PATCH_SCF_AND_RESTART" and apply_ai_qe_patch(scf_in, decision.get("patched_input")):
                        reset_job_for_new_scf(work_dir, name)
                        update_csv(name, "SCF_RESET (AI Patch from Phonon)")
                        git_sync(f"AI SCF Reset from Phonon: {name}")
                        return "AI_SCF_RESET"
                    elif act == "PATCH_PYTHON":
                        handle_ai_python_patch(name, decision.get("python_patch_suggestion"))

        print("      ❌ Phononen endgültig fehlgeschlagen.")
        update_csv(name, "SKIPPED (Phonon Crash)")
        git_sync(f"Phonon Crash, {name}")
        return "CRASH"

    current_nq = "2,2,2"
    if os.path.exists(ph_in):
        with open(ph_in, 'r') as f:
            nq_match = re.search(r"nq1\s*=\s*(\d+).*?nq2\s*=\s*(\d+).*?nq3\s*=\s*(\d+)", f.read(), re.DOTALL)
            if nq_match: current_nq = f"{nq_match.group(1)},{nq_match.group(2)},{nq_match.group(3)}"

    row_data = get_csv_full_info(name)
    already_stable = (row_data.get('Stabilität', '') == 'STABIL')

    if not already_stable:
        print(f"   🔍 PHASE 1: Stabilitätsanalyse für {name}...")
        write_ph_input(ph_in, nq=current_nq, search_sym=False, elph=False)
        if os.path.exists(ph_out): os.remove(ph_out)
        phase1_res = execute_ph_phase(is_elph_phase=False)
        if phase1_res != "DONE": return phase1_res

        min_f, stab = "-", "Unbekannt"
        with open(ph_out, 'r') as f:
            freqs = re.findall(r"freq\s+\(\s*\d+\)\s+=\s+([0-9\.\-]+)\s+\[THz\]", f.read())
            if freqs:
                min_f = min(float(x) for x in freqs)
                stab  = "STABIL" if min_f > -0.60 else "INSTABIL"

        _meta_ph = pe.parse_scf_metadata(scf_in)
        _stab_info = pe.analyze_phonon_stability(ph_out, nat=_meta_ph["nat"])
        if _stab_info["min_physical_thz"] is not None:
            min_f = round(_stab_info["min_physical_thz"], 6)
            stab = "STABIL" if _stab_info["stable"] else "INSTABIL"
            print(f"      🔬 Physik-Stabilität (Gamma-ASR): {_stab_info['reason']}")

        if stab == "INSTABIL":
            _is_hard_instab = isinstance(min_f, (int, float)) and float(min_f) <= -3.0
            if _is_hard_instab:
                print(f"   🛑 Starke dynamische Instabilität (Min Freq: {min_f} THz <= -3.0 THz) -> direkt INSTABIL (kein AI-Tuning).")
            else:
                print(f"   ⚠️ Grenzfall-Instabilität (Min Freq: {min_f} THz). Frage supraleiterAI zur Prüfung...")
            if (not _is_hard_instab) and AI_ENABLED and ai_budget_left > 0:
                decision = ask_ai_supervisor(
                    event_type="PHONON_UNSTABLE_CHECK",
                    job_name=name,
                    phase="PHONON_Stabilität",
                    input_file=scf_in,
                    output_file=ph_out,
                    mem_pct=round(psutil.virtual_memory().percent, 1),
                    extra_note=f"Min Freq = {min_f} THz. Prüfe ob numerisches Artefakt (z.B. zu grobes k-Gitter / Kohn-Anomalie / Smearing) -> dann PATCH_SCF_AND_RESTART mit besserer scf.in; falls echt instabil -> SKIP.",
                    extra_file=ph_in,
                )
                if decision:
                    act = str(decision.get("action", "SKIP")).upper()
                    if act == "PATCH_SCF_AND_RESTART" and apply_ai_qe_patch(scf_in, decision.get("patched_input")):
                        reset_job_for_new_scf(work_dir, name)
                        update_csv(name, "SCF_RESET (AI Stability Fix)", min_f="-", stab="-")
                        git_sync(f"AI Stability Fix SCF: {name}")
                        return "AI_SCF_RESET"
                    elif act == "PATCH_QE_INPUT" and apply_ai_qe_patch(ph_in, decision.get("patched_input")):
                        if os.path.exists(ph_out): os.remove(ph_out)
                        git_sync(f"AI Stability Fix PH: {name}")
                        return "AI_PH_RETRY"

            print(f"   🛑 Material ist INSTABIL (Min Freq: {min_f} THz). Überspringe El-Ph.")
            update_csv(name, "Fertig (Metall)", e_fermi, round(dos_val, 4), "JA", min_f=min_f, stab=stab)
            cleanup_heavy_files(work_dir, name)
            git_sync(f"Fertig: {name} (INSTABIL)")
            return "DONE"
        
        print(f"   ✅ Material ist STABIL (Min Freq: {min_f} THz). Gehe zu Phase 2...")
        update_csv(name, "Fertig (Metall)", e_fermi, round(dos_val, 4), "JA", min_f=min_f, stab=stab)

    is_resuming_phase2 = False
    if os.path.exists(ph_in):
        with open(ph_in, 'r') as f:
            if "electron_phonon" in f.read():
                is_resuming_phase2 = True

    tmp_path = os.path.join(work_dir, "tmp")
    if not is_resuming_phase2:
        print(f"   ⚛️ Erster Start von Phase 2 für {name}, Lösche Phase 1 Cache...")
        ph0_path = os.path.join(tmp_path, "_ph0")
        if os.path.exists(ph0_path): shutil.rmtree(ph0_path, ignore_errors=True)
        pass  # a2Fsave aus SCF für Phase 2 behalten
        for f in glob.glob(os.path.join(tmp_path, "*.dvscf*")):
            try: os.remove(f)
            except: pass
        if os.path.exists(ph_out): os.remove(ph_out)

    write_ph_input(ph_in, nq=current_nq, search_sym=False, elph=True)
    print("   ⚛️ PHASE 2: Berechne Elektron-Phonon-Kopplung...")
    return execute_ph_phase(is_elph_phase=True)

# =============================================================================
# 4. HAUPTPROGRAMM (AUTONOME JOB-SCHLEIFE BIS Tc)
# =============================================================================
def main():
    try:
        print("☁️ Führe initialen Git Pull aus...")
        initial_git_pull()
        flush_telegram_queue()
        
        set_logic_app_state("Enabled")
        print(f"\n\n{'='*40}\n🚀 NEUSTART SMART-PIPELINE ({DEFAULT_CORES} Cores), {datetime.now().strftime('%Y-%m-%d %H:%M')}\n{'='*40}\n")
        
        cleanup_system_memory()

        if os.path.exists(SIGNAL_FILE): os.remove(SIGNAL_FILE)
        if not os.path.exists(INPUTS_DIR): os.makedirs(INPUTS_DIR)
        
        input_files = sorted(glob.glob(os.path.join(INPUTS_DIR, "*.in")))
        _is_ai_restart = os.environ.pop("ZOS_AI_RESTART", "") == "1"
        send_notification(f"{'Neustart nach AI-Patch' if _is_ai_restart else 'Start'}: {len(input_files)} Jobs ({DEFAULT_CORES} Cores, AI={'ON' if AI_ENABLED else 'OFF'}).", force=(not _is_ai_restart), flush_queue=False)
        git_sync("🚀 Start")

        for input_file in input_files:
            name = os.path.basename(input_file).replace(".in", "")
            work_dir = os.path.join(WORK_DIR, f"RUN_{name}")
            scf_out = os.path.join(work_dir, "scf.out")
            
            if name in FORCE_RETRY_LIST:
                print(f"🔄 ERZWUNGENER NEUSTART für {name} (Lösche korrupten RUN-Ordner)...")
                if os.path.exists(work_dir): shutil.rmtree(work_dir, ignore_errors=True)
                update_csv(name, "NEW", "-", "-", "-", "-", "-")
            
            row_data = get_csv_full_info(name)
            last_status = row_data.get('Status', 'NEW')
            stability = row_data.get('Stabilität', '-')
            tc_status = str(row_data.get('Tc (K)', '-')).strip()
            lam_status = str(row_data.get('Lambda', '-')).strip()

            if not stability: stability = "-"
            if not tc_status: tc_status = "-"
            if not lam_status: lam_status = "-"

            if "SKIPPED" in last_status:
                print(f"⏩ Überspringe {name} (Status: {last_status})")
                continue
            
            if "Isolator" in last_status:
                cleanup_heavy_files(work_dir, name)
                print(f"⏩ Überspringe {name} (Ist ein Isolator)")
                continue

            if "Magnetisch" in last_status:
                cleanup_heavy_files(work_dir, name)
                print(f"⏩ Überspringe {name} (Bereits vollständig analysiert, MAGNETISCH)")
                continue

            if "Metall" in last_status:
                if stability == "INSTABIL":
                    cleanup_heavy_files(work_dir, name)
                    print(f"⏩ Überspringe {name} (Bereits vollständig analysiert, INSTABIL)")
                    continue
                elif stability == "STABIL" and tc_status != "-" and lam_status != "-":
                    cleanup_heavy_files(work_dir, name)
                    print(f"⏩ Überspringe {name} (Bereits vollständig analysiert, STABIL, Tc={tc_status}K)")
                    continue

            if "Metall" in last_status and (stability == "-" or stability == "Unbekannt"):
                print(f"🔄 Retry Phonon für {name} (Metall, aber Stabilität unbekannt)...")

            # Autonome Job-Schleife: Agent kann den gesamten Job (SCF -> DOS -> PH -> Q2R -> Matdyn -> Tc) neu aufsetzen
            ai_patched_scf = False
            for job_round in range(MAX_AI_PATCHES_PER_JOB + 1):
                ai_budget_left = MAX_AI_PATCHES_PER_JOB - job_round
                try:
                    if not os.path.exists(work_dir): os.makedirs(work_dir)
                    print(f"\n💎 Job: {name}" + (f" (AI-Runde {job_round}/{MAX_AI_PATCHES_PER_JOB})" if job_round > 0 else ""))
                    scf_in = os.path.join(work_dir, "scf.in")
                    dos_in = os.path.join(work_dir, "dos.in")
                    dos_log = os.path.join(work_dir, "dos.out")
                    dos_data = os.path.join(work_dir, f"{name}.dos")
                    ph_in, ph_out = os.path.join(work_dir, "ph.in"), os.path.join(work_dir, "ph.out")

                    if not os.path.exists(scf_in): shutil.copy(input_file, scf_in)

                    with open(scf_in, 'r') as f:
                        match = re.search(r"prefix\s*=\s*['\"]([^'\"]+)['\"]", f.read())
                        prefix = match.group(1) if match else "calc"

                    # SCF nur überspringen, wenn scf.out JOB DONE hat UND tmp/<prefix>.save gültig existiert
                    save_xml = os.path.join(work_dir, "tmp", f"{prefix}.save", "data-file-schema.xml")
                    scf_really_done = (
                        os.path.exists(scf_out)
                        and "JOB DONE" in open(scf_out, errors='ignore').read()
                        and is_xml_valid(save_xml)
                    )

                    if not scf_really_done:
                        if os.path.exists(scf_out):
                            print("      🔄 scf.out vorhanden, aber Wellenfunktionen in tmp/ fehlen -> Rechne SCF neu.")
                            os.remove(scf_out)
                        if os.path.exists(dos_data):
                            os.remove(dos_data)
                        update_csv(name, "Rechnet SCF...")
                        scf_result = run_scf_block(name, work_dir, scf_in, scf_out, ai_patched_initial=ai_patched_scf)
                        ai_patched_scf = False
                        if scf_result != "DONE":
                            git_sync(f"Failed SCF: {name} ({scf_result})")
                            break
                    else:
                        print(f"✅ {name} SCF und Wellenfunktionen sind vollständig vorhanden.")

                    if analyze_crash_reason(scf_out) != "DONE":
                        git_sync(f"Failed: {name}")
                        break

                    if not ensure_clean_scf_after_vcrelax(name, work_dir, scf_in, scf_out):
                        git_sync(f'Failed Final SCF: {name}')
                        continue
                    e_fermi = "-"
                    if os.path.exists(scf_out):
                        with open(scf_out, 'r', errors='ignore') as f:
                            content = f.read()
                            matches = re.findall(r"the Fermi energy is\s+([0-9\.\-]+)\s+eV", content, re.IGNORECASE)
                            if matches:
                                e_fermi = float(matches[-1])
                            else:
                                matches_iso = re.findall(r"highest occupied.*level[s]?\s*\(ev\):\s+([0-9\.\-]+)", content, re.IGNORECASE)
                                if matches_iso:
                                    e_fermi = float(matches_iso[-1])

                    update_csv(name, "Rechnet DOS...", e_fermi=e_fermi)
                    
                    if not os.path.exists(dos_data):
                        with open(dos_in, "w") as f: 
                            f.write(f"&DOS\n prefix='{prefix}', outdir='./tmp', fildos='{name}.dos', Emin=-20.0, Emax=30.0, DeltaE=0.1 /\n")
                        with open(dos_in, "r") as f_in, open(dos_log, "w") as f_out:
                            subprocess.run([DOS_EXE], stdin=f_in, stdout=f_out, stderr=subprocess.STDOUT, cwd=work_dir)

                    dos_crash = analyze_crash_reason(dos_log)
                    if dos_crash == "XML_ERROR" or dos_crash == "WF_COLLECT_ERROR":
                        print("      🧨 FATAL, DOS.x meldet korrupte XML/Wellenfunktionen -> SCF-Neustart.")
                        reset_job_for_new_scf(work_dir, name)
                        update_csv(name, "SCF_RESET (XML Error in DOS)")
                        continue

                    is_metal, dos_val = False, 0.0
                    if os.path.exists(dos_data) and e_fermi != "-":
                        closest_diff = 99.9
                        with open(dos_data, 'r') as f:
                            for line in f:
                                if line.strip().startswith("#"): continue
                                p = line.split()
                                if len(p) >= 2:
                                    try:
                                        e, d = float(p[0]), float(p[1])
                                        if abs(e - e_fermi) < closest_diff:
                                            closest_diff = abs(e - e_fermi)
                                            dos_val = d
                                    except Exception: continue
                        is_metal = dos_val > DOS_THRESHOLD

                    if not is_metal:
                        print(f"   🛑 Isolator (DOS={dos_val:.3f}).")
                        update_csv(name, "Fertig (Isolator)", e_fermi, round(dos_val, 4), "NEIN")
                        cleanup_heavy_files(work_dir, name)
                        git_sync(f"Fertig: {name} (Isolator)")
                        break

                    _meta_m = pe.parse_scf_metadata(scf_in)
                    _mag_info = pe.run_magnetism_precheck(work_dir, scf_in, PW_EXE, cores=DEFAULT_CORES)
                    _fsm_info = pe.run_fsm_stoner_check(work_dir, scf_in, PW_EXE, dos_val, mag_info=_mag_info, cores=DEFAULT_CORES)
                    _pflags_pre = pe.get_physics_flags(_meta_m["elements"], dos_val, _meta_m["nat"], mag_info=_mag_info, fsm_info=_fsm_info, scf_in=scf_in, pseudo_dir=PSEUDO_DIR)
                    if _mag_info.get("checked"):
                        print(f"   🧲 Magnetismus-Check (nspin=2): {_mag_info['type']} (tot={_mag_info['tot_mag_per_atom']:.2f}, abs={_mag_info['abs_mag_per_atom']:.2f} uB/Atom) | Flags: {_pflags_pre}")
                    if _fsm_info.get("checked"):
                        print(f"   🌀 FSM-Stoner-Check: S={_fsm_info['stoner_S']:.2f} (I*Ns={_fsm_info['I_Ns']:.2f}, dE={_fsm_info['dE_meV_atom']:.2f} meV/Atom)")
                    if _mag_info.get("is_magnetic") and _mag_info.get("abs_mag_per_atom", 0.0) > 0.35:
                        print(f"   🛑 Stark magnetisch ({_mag_info['type']}) -> konventionelle BCS-Supraleitung unterdrückt.")
                        update_csv(name, "Fertig (Magnetisch)", e_fermi, round(dos_val, 4), "JA", stab="MAGNETISCH", tc="0.0", physics_flags=_pflags_pre)
                        send_notification(f"🧲 Magnetisch (übersprungen): {name} | {_pflags_pre}")
                        cleanup_heavy_files(work_dir, name)
                        git_sync(f"Fertig: {name} (Magnetisch)")
                        break
                    print(f"   ⚡ Metall (DOS={dos_val:.3f}, Flags={_pflags_pre}). Berechne Phononen...")
                    update_csv(name, "Rechnet Phononen...", e_fermi, round(dos_val, 4), "JA", stoner_s=(_fsm_info["stoner_S"] if _fsm_info.get("checked") else "-"), physics_flags=_pflags_pre)
                    
                    row_cur = get_csv_full_info(name)
                    cur_stab = row_cur.get('Stabilität', '-')
                    phonon_already_done = (os.path.exists(ph_out) and "JOB DONE" in open(ph_out, errors='ignore').read())

                    if phonon_already_done and cur_stab == "STABIL":
                        a2f_files = glob.glob(os.path.join(work_dir, "tmp", "*.a2Fsave*"))
                        if not a2f_files:
                            print("      ⚠️ JOB DONE aber .a2Fsave fehlt -> Starte El-Ph Phase 2.")
                            phonon_already_done = False

                    if not phonon_already_done:
                        ph_result = run_phonon_block(
                            name, work_dir, scf_in, scf_out,
                            ph_in, ph_out, e_fermi, dos_val,
                            ai_budget_left=ai_budget_left)
                        if ph_result in ("AI_SCF_RESET", "SCF_RESET"):
                            ai_patched_scf = (ph_result == "AI_SCF_RESET")
                            continue
                        if ph_result == "AI_PH_RETRY":
                            continue
                        if ph_result != "DONE":
                            break
                    
                    row_data_updated = get_csv_full_info(name)
                    stability_updated = (row_data_updated.get('Stabilität') or '-').strip()
                    min_f_updated = (row_data_updated.get('Min Freq (THz)') or '-').strip()

                    if stability_updated not in ("STABIL", "INSTABIL") and os.path.exists(ph_out):
                        freqs = re.findall(r"freq\s+\(\s*\d+\)\s+=\s+([0-9\.\-]+)\s+\[THz\]", open(ph_out, errors='ignore').read())
                        if freqs:
                            min_f_updated = min(float(x) for x in freqs)
                            stability_updated = "STABIL" if min_f_updated > -0.05 else "INSTABIL"
                            update_csv(name, "Fertig (Metall)", e_fermi, round(dos_val, 4), "JA", min_f=min_f_updated, stab=stability_updated)

                    if stability_updated == "INSTABIL":
                        break

                    if stability_updated == "STABIL":
                        q2r_in = os.path.join(work_dir, "q2r.in")
                        q2r_out = os.path.join(work_dir, "q2r.out")
                        matdyn_in = os.path.join(work_dir, "matdyn.in")
                        matdyn_out = os.path.join(work_dir, "matdyn.out")

                        update_csv(name, "Rechnet El-Ph (Q2R)...", e_fermi, round(dos_val, 4), "JA", min_f=min_f_updated, stab=stability_updated)

                        if not (os.path.exists(q2r_out) and "JOB DONE" in open(q2r_out, errors='ignore').read()):
                            print("   4️⃣  Q2R...")
                            if not os.path.exists(q2r_in):
                                with open(q2r_in, "w") as f:
                                    f.write(f"&input\n fildyn='{name}.dyn',\n zasr='simple',\n flfrc='{name}.fc',\n la2F=.true.\n/\n")
                            with open(q2r_in, "r") as fi, open(q2r_out, "w") as fo:
                                subprocess.run([Q2R_EXE], stdin=fi, stdout=fo, stderr=subprocess.STDOUT, cwd=work_dir)

                        if not (os.path.exists(q2r_out) and "JOB DONE" in open(q2r_out, errors='ignore').read()):
                            print(f"      ❌ Q2R fehlgeschlagen!")
                            print_error_log(q2r_out, "Q2R ERROR LOG")
                            if AI_ENABLED and ai_budget_left > 0:
                                decision = ask_ai_supervisor(
                                    event_type="Q2R_CRASH", job_name=name, phase="Q2R",
                                    input_file=q2r_in, output_file=q2r_out, extra_file=ph_in,
                                    extra_note="Q2R fehlgeschlagen. Patche q2r.in (PATCH_QE_INPUT) oder starte SCF neu (PATCH_SCF_AND_RESTART)."
                                )
                                if decision:
                                    act = str(decision.get("action", "SKIP")).upper()
                                    if act == "PATCH_QE_INPUT" and apply_ai_qe_patch(q2r_in, decision.get("patched_input")):
                                        if os.path.exists(q2r_out): os.remove(q2r_out)
                                        continue
                                    elif act == "PATCH_SCF_AND_RESTART" and apply_ai_qe_patch(scf_in, decision.get("patched_input")):
                                        reset_job_for_new_scf(work_dir, name)
                                        ai_patched_scf = True
                                        continue
                            update_csv(name, "ERROR (Q2R Crash)")
                            git_sync(f"Q2R Crash: {name}")
                            break

                        update_csv(name, "Rechnet El-Ph (Matdyn)...", e_fermi, round(dos_val, 4), "JA", min_f=min_f_updated, stab=stability_updated)

                        if not (os.path.exists(matdyn_out) and "JOB DONE" in open(matdyn_out, errors='ignore').read()):
                            print("   5️⃣  Matdyn...")
                            if not os.path.exists(matdyn_in):
                                with open(matdyn_in, "w") as f:
                                    f.write(f"&input\n asr='simple',\n flfrc='{name}.fc',\n flfrq='{name}.freq',\n dos=.true.,\n fldos='{name}.phdos',\n la2F=.true.,\n nk1=10, nk2=10, nk3=10\n/\n")
                            with open(matdyn_in, "r") as fi, open(matdyn_out, "w") as fo:
                                subprocess.run([MATDYN_EXE], stdin=fi, stdout=fo, stderr=subprocess.STDOUT, cwd=work_dir)

                        if not (os.path.exists(matdyn_out) and "JOB DONE" in open(matdyn_out, errors='ignore').read()):
                            print(f"      ❌ Matdyn fehlgeschlagen!")
                            print_error_log(matdyn_out, "MATDYN ERROR LOG")
                            if AI_ENABLED and ai_budget_left > 0:
                                decision = ask_ai_supervisor(
                                    event_type="MATDYN_CRASH", job_name=name, phase="MATDYN",
                                    input_file=matdyn_in, output_file=matdyn_out, extra_file=q2r_in,
                                    extra_note="Matdyn fehlgeschlagen. Patche matdyn.in (PATCH_QE_INPUT) oder starte SCF neu (PATCH_SCF_AND_RESTART)."
                                )
                                if decision:
                                    act = str(decision.get("action", "SKIP")).upper()
                                    if act == "PATCH_QE_INPUT" and apply_ai_qe_patch(matdyn_in, decision.get("patched_input")):
                                        if os.path.exists(matdyn_out): os.remove(matdyn_out)
                                        continue
                                    elif act == "PATCH_SCF_AND_RESTART" and apply_ai_qe_patch(scf_in, decision.get("patched_input")):
                                        reset_job_for_new_scf(work_dir, name)
                                        ai_patched_scf = True
                                        continue
                            update_csv(name, "ERROR (Matdyn Crash)")
                            git_sync(f"Matdyn Crash: {name}")
                            break

                        lam, wlog, tc = "-", "-", "-"
                        if os.path.exists(matdyn_out) and "JOB DONE" in open(matdyn_out, errors="ignore").read():
                            _meta_sc = pe.parse_scf_metadata(scf_in)
                            _stoner_val = _fsm_info.get("stoner_S") if "_fsm_info" in locals() and _fsm_info.get("checked") else None
                            _sc_res = pe.evaluate_superconductivity(work_dir, dos_cell_ev=dos_val, nat=_meta_sc["nat"], stoner_S=_stoner_val)
                            if _sc_res:
                                _stage_tag = "Stage1_2x2x2"
                                print(f"      📊 Stufe 1 ({_sc_res['source']}): lam={_sc_res['lambda']}, wlog={_sc_res['omega_log']} K, mu*={_sc_res['mu_star']}, lam_sf={_sc_res['lambda_sf']}, Tc_AD={_sc_res['tc_allen_dynes']} K, Tc_Eli={_sc_res['tc_eliashberg']} K")
                                if max(_sc_res["tc_allen_dynes"], _sc_res["tc_eliashberg"]) >= 12.0:
                                    _s2_res = pe.run_stage2_dense_elph(name, work_dir, scf_in, PW_EXE, PH_EXE, Q2R_EXE, MATDYN_EXE, dos_cell_ev=dos_val, stoner_S=_stoner_val, cores=DEFAULT_CORES)
                                    if _s2_res:
                                        _sc_res, _stage_tag = _s2_res, _s2_res.get("stage", "Stage2_4x4x4")
                                lam, wlog, tc = str(_sc_res["lambda"]), str(_sc_res["omega_log"]), _sc_res["tc_eliashberg"]
                                _pflags_fin = pe.get_physics_flags(_meta_sc["elements"], dos_val, _meta_sc["nat"], mag_info=(_mag_info if "_mag_info" in locals() else None), fsm_info=(_fsm_info if "_fsm_info" in locals() else None), scf_in=scf_in, pseudo_dir=PSEUDO_DIR)
                                if _sc_res.get("smear_spread_pct", 0.0) > 40.0:
                                    _pflags_fin = (_pflags_fin + ";" if _pflags_fin != "OK" else "") + f"SMEAR_SENS({_sc_res['smear_spread_pct']:.0f}%)"
                                if _sc_res.get("gap_ratio") and float(tc) > 0.5:
                                    print(f"      📐 Starkkopplung: 2*Delta_0/(kB*Tc) = {_sc_res['gap_ratio']} (BCS=3.53) | Smearing-Spread = {_sc_res.get('smear_spread_pct', 0.0):.1f}%")
                                update_csv(name, "Fertig (Metall)", e_fermi, round(dos_val, 4), "JA", lam=lam, wlog=wlog, tc=tc, mu_star=_sc_res["mu_star"], stoner_s=(_stoner_val if _stoner_val is not None else "-"), lam_sf=_sc_res["lambda_sf"], tc_ad=_sc_res["tc_allen_dynes"], tc_eli=_sc_res["tc_eliashberg"], stage=_stage_tag, physics_flags=_pflags_fin)

                        if tc == "-" and AI_ENABLED and ai_budget_left > 0:
                            print("      ⚠️ Matdyn fertig, aber lambda/omega_log/Tc fehlen -> Frage supraleiterAI...")
                            decision = ask_ai_supervisor(
                                event_type="TC_MISSING_AFTER_MATDYN", job_name=name, phase="MATDYN",
                                input_file=matdyn_in, output_file=matdyn_out, extra_file=ph_in,
                                extra_note="Matdyn lief durch, aber lambda/omega_log konnten nicht extrahiert werden. Patche matdyn.in oder starte neu."
                            )
                            if decision:
                                act = str(decision.get("action", "SKIP")).upper()
                                if act == "PATCH_QE_INPUT" and apply_ai_qe_patch(matdyn_in, decision.get("patched_input")):
                                    if os.path.exists(matdyn_out): os.remove(matdyn_out)
                                    continue
                                elif act == "PATCH_SCF_AND_RESTART" and apply_ai_qe_patch(scf_in, decision.get("patched_input")):
                                    reset_job_for_new_scf(work_dir, name)
                                    ai_patched_scf = True
                                    continue

                        update_csv(name, "Fertig (Metall)", e_fermi, round(dos_val, 4), "JA", min_f=min_f_updated, stab=stability_updated, lam=lam, wlog=wlog, tc=tc)
                        send_notification(f"✅ Fertig: {name} | lambda={lam}, omega_log={wlog} K, Tc={tc} K")
                        cleanup_heavy_files(work_dir, name)
                        git_sync(f"Fertig: {name} (Tc={tc}K)")
                        break

                except Exception as job_err:
                    print(f"🚨 Fehler bei Job {name}: {job_err}")
                    update_csv(name, f"ERROR (Python: {str(job_err)[:30]})")
                    break

        send_notification("🎉 Alle Jobs erledigt – VM wird jetzt deallokiert.", force=True)
        
        with open(SIGNAL_FILE, "w") as f: f.write(f"Status: Fertig\nTimestamp: {time.ctime()}")
        git_sync("🏁 Finaler Sync vor Shutdown (Erfolgreich)")
        set_logic_app_state("Disabled")
        print("🛑 Deallokiere VM über Azure CLI...")
        deallocate_vm() 
        
        if os.name != 'nt': 
            if is_ssh_session_active():
                print("🛑 Shutdown blockiert (Aktive SSH-Sitzung erkannt!)")
                git_sync("🛑 Shutdown blockiert (SSH aktiv)")
            else:
                print("🛑 Fahre System herunter...")
                os.system("sudo shutdown -h now")

    except Exception as e:
        full_error = f"\n\n🚨 KRITISCHER ABSTURZ ({datetime.now()})\n{e}\n{traceback.format_exc()}\n"
        print(full_error)
        git_sync("🚨 Notfall Sync nach Skript-Absturz")
        send_notification(f"🚨 KRITISCHER FEHLER: {e} -> VM wird deallokiert.", force=True)
        
        set_logic_app_state("Disabled")
        print("🛑 Deallokiere VM über Azure CLI nach Crash...")
        deallocate_vm()
        if os.name != 'nt': os.system("sudo shutdown -h now")
        sys.exit()

if __name__ == "__main__":
    main()