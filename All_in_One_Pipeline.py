import os
import shutil
import subprocess
import time
import glob
import re
import sys
import traceback
import requestsimport os
import shutil
import subprocess
import time
import glob
import re
import sys
import json
import ast
import traceback
import requests
import csv
import psutil
import math
import signal
from datetime import datetime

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
# Telegram Token sicher aus Datei lesen (Github Secret Scanning Schutz)
try:
    TELEGRAM_TOKEN = open("/home/marco/.telegram_token").read().strip()
except Exception:
    TELEGRAM_TOKEN = ""
    print("⚠️ Telegram-Token Datei nicht gefunden!")

# Azure Foundry API Key sicher aus Datei lesen (Fallback für direkten Endpunkt)
try:
    AZURE_OPENAI_KEY = open("/home/marco/.azure_openai_key").read().strip()
except Exception:
    AZURE_OPENAI_KEY = ""

TELEGRAM_CHAT_ID = "711461437"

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

# KI-Agent Konfiguration (Variante B: Persistenter Thread über alle Materialien)
AI_ENABLED = True
AI_PROJECT_ENDPOINT = "https://zos-supraleiter-ai.services.ai.azure.com/api/projects/rg-supraleiter-se-proj"
AI_OPENAI_ENDPOINT = "https://zos-supraleiter-ai.openai.azure.com/openai/v1"
AI_AGENT_NAME = "supraleiterAI"
AI_MODEL_DEPLOYMENT = "DeepSeek-V4-Pro"
AI_CONVERSATION_FILE = "/home/marco/.supraleiter_agent_conversation"
AI_HISTORY_FALLBACK_FILE = "/home/marco/.supraleiter_agent_history.json"
AI_IDLE_CHECK_SECONDS = 600        # 10 Min: CPU < 5% und kein Log-Fortschritt -> KI fragen
AI_STALL_CHECK_SECONDS = 1800      # 30 Min: Kein Log-Fortschritt trotz CPU -> KI fragen
MAX_AI_PATCHES_PER_JOB = 2         # Maximal 2 KI-Patches pro Job (Schutz vor Endlosschleifen)
ALLOW_AUTO_PYTHON_PATCH = False    # False = speichert Code-Patch sicher als Datei; True = patcht nach AST-Prüfung

FORCE_RETRY_LIST = []

WORK_DIR = os.path.dirname(os.path.abspath(__file__))
INPUTS_DIR = os.path.join(WORK_DIR, "Inputs")
PSEUDO_DIR = os.path.join(WORK_DIR, "pseudo")
SIGNAL_FILE = os.path.join(WORK_DIR, "rechnung_fertig.txt")
CSV_FILE = os.path.join(WORK_DIR, "Final_Electronic_Check.csv")

TXT_LOG_FILE = os.path.join(WORK_DIR, "pipeline_output.txt")
BACKUP_LOG_FILE = os.path.join(WORK_DIR, "pipeline_output_backup.txt")

# Korrekte feste Pfade nach dem VM-Update (QE 7.6)
PW_EXE = "/home/marco/qe-source/bin/pw.x"
PH_EXE = "/home/marco/qe-source/bin/ph.x"
DOS_EXE = "/home/marco/qe-source/bin/dos.x"
Q2R_EXE = "/home/marco/qe-source/bin/q2r.x"
MATDYN_EXE = "/home/marco/qe-source/bin/matdyn.x"

# =============================================================================
# 2. HELFER & GIT & CLEANUP
# =============================================================================
def backup_log_file():
    truncate_log(TXT_LOG_FILE, max_size_mb=1.0)
    if os.path.exists(TXT_LOG_FILE):
        try: shutil.copy(TXT_LOG_FILE, BACKUP_LOG_FILE)
        except: pass

def send_notification(message):
    if not TELEGRAM_TOKEN: return
    try:
        url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
        payload = {"chat_id": TELEGRAM_CHAT_ID, "text": f"🛡️ HPC: {message}"}
        requests.post(url, data=payload, timeout=10)
    except Exception: pass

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

def initial_git_pull():
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    try:
        subprocess.run(["git", "pull", "origin", "main", "--strategy-option=ours", "--no-rebase"], cwd=WORK_DIR, env=env, timeout=60, capture_output=True)
    except Exception as e:
        print(f"⚠️ Initialer Git Pull Fehler: {e}")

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
# 2B. KI-SUPERVISOR (FOUNDRY AGENT supraleiterAI + PERSISTENTE HISTORIE)
# =============================================================================
AI_SYSTEM_INSTRUCTIONS = (
    "Du bist ein physikalischer HPC-Supervisor für Quantum ESPRESSO 7.6 (DFT, SCF, DFPT/Phononen, Supraleiter). "
    "Analysiere CPU/RAM-Status, Laufzeit, Log-Ausschnitt und Input-Datei. "
    "Achte auf physikalische Korrektheit (keine unphysikalischen Smearing- oder Cutoff-Manipulationen, die Ergebnisse verfälschen). "
    "Antworte AUSSCHLIESSLICH mit einem gültigen JSON-Objekt ohne zusätzlichen Text außerhalb des JSON:\n"
    "{\n"
    '  "action": "WAIT" | "KILL_AND_RESTART" | "PATCH_QE_INPUT" | "PATCH_PYTHON" | "SKIP",\n'
    '  "wait_minutes": 15,\n'
    '  "reason": "Kurze physikalische/technische Begründung",\n'
    '  "patched_input": "Kompletter neuer Inhalt der .in Datei oder null",\n'
    '  "python_patch_suggestion": "Konkreter Python-Code-Fix oder null"\n'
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
    """Variante B: Persistente Conversation direkt über Microsoft Foundry Agent supraleiterAI."""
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
            # Falls alter Thread serverseitig abgelaufen ist, einmal sauber neu anlegen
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

def ask_ai_supervisor(event_type, job_name, phase, input_file, output_file, cpu_pct=None, mem_pct=None, idle_sec=0, extra_note=""):
    """Ruft supraleiterAI auf und liefert eine strukturierte Steuerentscheidung."""
    if not AI_ENABLED:
        return None

    user_message = (
        f"EREIGNIS: {event_type}\n"
        f"JOB: {job_name} | PHASE: {phase}\n"
        f"SYSTEM: CPU_Prozessbaum={cpu_pct}% | RAM={mem_pct}% | Ohne_Log_Wachstum={int(idle_sec)}s | Cores={DEFAULT_CORES}\n"
        f"HINWEIS: {extra_note}\n\n"
        f"=== AKTUELLE INPUT-DATEI ({os.path.basename(input_file)}) ===\n"
        f"{_read_file_safe(input_file)}\n\n"
        f"=== LETZTE 90 ZEILEN LOG ({os.path.basename(output_file)}) ===\n"
        f"{_read_tail(output_file, 90)}\n\n"
        f"{AI_SYSTEM_INSTRUCTIONS}"
    )

    raw_reply = None
    try:
        print(f"      🤖 Frage Foundry-Agent '{AI_AGENT_NAME}' ({event_type})...")
        raw_reply = _call_foundry_agent(user_message)
    except Exception as e_agent:
        print(f"      ⚠️ Foundry-Agent Auth/Aufruf fehlgeschlagen ({e_agent}) -> Nutze API-Key-Fallback...")
        try:
            raw_reply = _call_openai_fallback(user_message)
        except Exception as e_fb:
            print(f"      ❌ KI-Supervisor nicht erreichbar: {e_fb}")
            return None

    decision = _parse_ai_json(raw_reply)
    if not decision or "action" not in decision:
        print(f"      ⚠️ Ungültige KI-Antwort (kein JSON): {str(raw_reply)[:200]}")
        return None

    print(f"      🧠 KI-Entscheidung [{decision.get('action')}]: {decision.get('reason', '-')}")
    send_notification(f"🤖 {job_name} ({phase}/{event_type}): {decision.get('action')} - {decision.get('reason', '')[:160]}")
    return decision

def apply_ai_qe_patch(input_file, patched_content):
    if not patched_content or not isinstance(patched_content, str):
        return False
    upper = patched_content.upper()
    if ("&CONTROL" not in upper and "&INPUTPH" not in upper) or "/" not in patched_content:
        print("      ⚠️ KI-Input-Patch verworfen (keine gültige QE-Namelist erkannt).")
        return False
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    try:
        if os.path.exists(input_file):
            shutil.copy(input_file, f"{input_file}.pre_ai_{ts}.bak")
        with open(input_file, 'w') as f:
            f.write(patched_content.strip() + "\n")
        print(f"      🩹 KI-Patch erfolgreich in {os.path.basename(input_file)} geschrieben (Backup erstellt).")
        return True
    except Exception as e:
        print(f"      ❌ Fehler beim Schreiben des KI-Patches: {e}")
        return False

def handle_ai_python_patch(job_name, suggestion):
    if not suggestion or not isinstance(suggestion, str):
        return
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    patch_file = os.path.join(WORK_DIR, f"ai_python_patch_{job_name}_{ts}.txt")
    try:
        with open(patch_file, 'w') as f:
            f.write(suggestion)
        print(f"      📝 KI-Python-Vorschlag gespeichert: {os.path.basename(patch_file)}")
    except Exception:
        pass

    if ALLOW_AUTO_PYTHON_PATCH:
        try:
            ast.parse(suggestion)
            script_path = os.path.abspath(__file__)
            shutil.copy(script_path, f"{script_path}.bak_{ts}")
            with open(script_path, 'w') as f:
                f.write(suggestion)
            print("      🩹 Python-Skript nach erfolgreicher AST-Prüfung automatisch gepatcht.")
            git_sync(f"AI Auto-Patch Python ({job_name})")
        except SyntaxError as se:
            print(f"      ⚠️ Auto-Python-Patch wegen Syntaxfehler verworfen: {se}")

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

def update_csv(name, status, e_fermi="-", dos_val="-", is_metal="-", min_f="-", stab="-", lam="-", wlog="-", tc="-"):
    fieldnames = ['Name', 'Status', 'Fermi Energie (eV)', 'DOS @ Fermi', 'Metall?', 'Min Freq (THz)', 'Stabilität', 'Lambda', 'Omega_log (K)', 'Tc (K)', 'Timestamp']
    rows = []
    if os.path.exists(CSV_FILE):
        with open(CSV_FILE, 'r') as f: 
            reader = csv.DictReader(f)
            if reader.fieldnames:
                for ef in reader.fieldnames:
                    if ef not in fieldnames: fieldnames.append(ef)
            rows = list(reader)
    found = False
    for row in rows:
        if row['Name'] == name:
            row.update({'Status': status, 'Timestamp': datetime.now().strftime("%Y-%m-%d %H:%M")})
            if e_fermi != "-": row['Fermi Energie (eV)'] = str(e_fermi)
            if dos_val != "-": row['DOS @ Fermi'] = str(dos_val)
            if is_metal != "-": row['Metall?'] = str(is_metal)
            if min_f != "-": row['Min Freq (THz)'] = str(min_f)
            if stab != "-": row['Stabilität'] = str(stab)
            if lam != "-": row['Lambda'] = str(lam)
            if wlog != "-": row['Omega_log (K)'] = str(wlog)
            if tc != "-": row['Tc (K)'] = str(tc)
            found = True
            break
    if not found:
        new_row = {'Name': name, 'Status': status, 'Fermi Energie (eV)': str(e_fermi), 'DOS @ Fermi': str(dos_val), 'Metall?': str(is_metal), 'Min Freq (THz)': str(min_f), 'Stabilität': str(stab), 'Timestamp': datetime.now().strftime("%Y-%m-%d %H:%M")}
        if lam != "-": new_row['Lambda'] = str(lam)
        if wlog != "-": new_row['Omega_log (K)'] = str(wlog)
        if tc != "-": new_row['Tc (K)'] = str(tc)
        rows.append(new_row)
        
    with open(CSV_FILE, 'w', newline='') as f:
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

    # Löscht den _ph0 / tmp Ordner restlos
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
            
        # --- S-MATRIX / STRUKTUR KOLLAPS CHECK ---
        if "s matrix not positive definite" in lines_lower or "cdiaghg" in lines_lower:
            print("      💥 FATAL: S-Matrix nicht positiv definit (Struktur kollabiert!).")
            return "S_MATRIX_ERROR"
        # -----------------------------------------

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

def fix_input_file(input_file, iteration_count=0):
    with open(input_file, 'r') as f: content = f.read()
    corr_path = PSEUDO_DIR.replace("\\", "/") + "/"
    if "pseudo_dir" in content: content = re.sub(r"pseudo_dir\s*=\s*['\"].*['\"]", f"pseudo_dir='{corr_path}'", content)
    else: content = content.replace("&CONTROL", f"&CONTROL\n pseudo_dir='{corr_path}',")

    if "mixing_mode" in content: content = re.sub(r"mixing_mode\s*=\s*['\"][a-zA-Z\-]+['\"]", "mixing_mode='local-TF'", content)
    else: content = content.replace("&ELECTRONS", "&ELECTRONS\n mixing_mode='local-TF',")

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
# 6. SCF-BLOCK OHNE EXTERNE CHECKPOINTS (MIT STUFE-1/STUFE-2 WATCHDOG)
# =============================================================================
def run_monitored_pw(input_file, output_file, cwd, active_cores, job_name="unknown", ai_patched=False):
    if not ai_patched:
        fix_input_file(input_file, 0)
    last_git_sync = time.time()

    while True:
        with open(input_file, 'r') as f: content = f.read()
        tmp_dir = os.path.join(cwd, "tmp") 

        if "wf_collect" in content: content = re.sub(r"wf_collect\s*=\s*\.?[a-zA-Z]+\.?", "wf_collect=.true.", content)
        else: content = content.replace("&CONTROL", "&CONTROL\n wf_collect=.true.,")

        prefix_match = re.search(r"prefix\s*=\s*['\"]([^'\"]+)['\"]", content)
        current_prefix = prefix_match.group(1) if prefix_match else "calc"
        xml_path = os.path.join(tmp_dir, f"{current_prefix}.save", "data-file-schema.xml")
        
        mode = 'from_scratch'
        
        # Native QE Restart Logik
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

                    # Stufe 1: Lokaler Idle-/Stall-Watchdog (0 Tokens)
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
                                elif act == "PATCH_QE_INPUT":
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

def run_scf_block(name, work_dir, scf_in, scf_out):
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
    ai_patched_next = False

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

            # Vor endgültigem Abbruch einmal KI-Supervisor um Diagnose/Patch bitten
            is_terminal_crash = reason in ["NON_CONVERGED", "S_MATRIX_ERROR"] or (crash_counter + 1 >= 3)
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
                    if act == "PATCH_QE_INPUT" and apply_ai_qe_patch(scf_in, decision.get("patched_input")):
                        ai_patches_used += 1
                        ai_patched_next = True
                        crash_counter = 0
                        tmp_p = os.path.join(work_dir, "tmp")
                        if os.path.exists(tmp_p): shutil.rmtree(tmp_p, ignore_errors=True)
                        if os.path.exists(scf_out): os.remove(scf_out)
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

# --- ROBUSTE PHONON WRAPPER OHNE EXTERNE CHECKPOINTS (MIT STUFE-1/STUFE-2 WATCHDOG) ---
def run_monitored_ph(input_file, output_file, cwd, active_cores, job_name="unknown", phase_label="PHONON"):
    last_git_sync = time.time()
    with open(input_file, 'r') as f: content = f.read()
    if os.path.exists(output_file):
        if "recover" not in content: content = content.replace("&INPUTPH", "&INPUTPH\n recover=.true.,")
    
    run_input = input_file + ".run"
    with open(run_input, 'w') as f: f.write(content)
    
    file_mode = 'a' if "recover=.true." in content else 'w'
    cleanup_system_memory()

    with open(run_input, 'r') as f_in, open(output_file, file_mode) as f_out:
        cmd = ["mpirun", "--oversubscribe", "-np", str(active_cores), PH_EXE]
        print(f"      ⚙️ Starte PHONONEN (Cores: {active_cores})...")
        process = subprocess.Popen(cmd, stdin=f_in, stdout=f_out, stderr=subprocess.STDOUT, cwd=cwd, start_new_session=True)

        last_log_size = os.path.getsize(output_file) if os.path.exists(output_file) else 0
        last_progress_ts = time.time()
        low_cpu_since = None
        ai_wait_until = 0.0
        
        try:
            while process.poll() is None:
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

                # Stufe 1: Lokaler Idle-/Stall-Watchdog (0 Tokens)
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
                    elif no_log_sec >= AI_STALL_CHECK_SECONDS * 2:  # Phononen dürfen länger still rechnen (60 Min)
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
# 7. PHONON-BLOCK (STRATEGIE A: 2-PHASEN-LOGIK)
# =============================================================================
def run_phonon_block(name, work_dir, scf_in, scf_out, ph_in, ph_out, e_fermi, dos_val):
    with open(scf_in, 'r') as f:
        match  = re.search(r"prefix\s*=\s*['\"]([^'\"]+)['\"]", f.read())
        prefix = match.group(1) if match else "calc"

    def write_ph_input(fname, tr2="1.0d-14", nq="2,2,2", search_sym=True, elph=False):
        nq1, nq2, nq3 = nq.split(",")
        sym_line = " search_sym=.false.,\n" if not search_sym else ""
        elph_lines = " fildvscf='dvscf',\n electron_phonon='interpolated',\n" if elph else ""
        with open(fname, "w") as f:
            f.write(
                f"Phonons\n&INPUTPH\n"
                f" tr2_ph={tr2},\n"
                f" prefix='{prefix}',\n"
                f" outdir='./tmp',\n"
                f" fildyn='{name}.dyn',\n"
                f" ldisp=.true.,\n"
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
            ph_res = run_monitored_ph(ph_in, ph_out, work_dir, ph_cores, job_name=name, phase_label=f"PHONON_{phase_name}")
            if ph_res == "DONE": return "DONE"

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
                    tmp_save = os.path.join(work_dir, "tmp")
                    if os.path.exists(tmp_save): shutil.rmtree(tmp_save, ignore_errors=True)
                    if os.path.exists(scf_out): os.remove(scf_out)
                    update_csv(name, "SCF_RESET (WF_Collect)")
                    return "SCF_RESET"

            if crash_reason in ["XML_ERROR"]:
                print("      🧨 XML korrupt -> SCF-Reset.")
                tmp_save = os.path.join(work_dir, "tmp")
                if os.path.exists(tmp_save): shutil.rmtree(tmp_save, ignore_errors=True)
                if os.path.exists(scf_out):  os.remove(scf_out)
                update_csv(name, "SCF_RESET (XML Error)")
                return "SCF_RESET"

            if crash_reason in ["SYMMETRY_ERROR", "FFT_SYMMETRY_ERROR"]:
                print("      🧩 Symmetrie-Problem -> nosym injizieren + SCF-Reset.")
                source_in = os.path.join(INPUTS_DIR, f"{name}.in")
                if os.path.exists(source_in):
                    with open(source_in, 'r') as f: c = f.read()
                    if "nosym" not in c:
                        c = c.replace("&SYSTEM", "&SYSTEM\n nosym=.true.,")
                        with open(source_in, 'w') as f: f.write(c)
                if os.path.exists(work_dir): shutil.rmtree(work_dir, ignore_errors=True)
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

            elif AI_ENABLED and ai_patches_used < MAX_AI_PATCHES_PER_JOB:
                decision = ask_ai_supervisor(
                    event_type=f"PHONON_FINAL_CRASH_{crash_reason}",
                    job_name=name,
                    phase=f"PHONON_{phase_name}",
                    input_file=ph_in,
                    output_file=ph_out,
                    mem_pct=round(psutil.virtual_memory().percent, 1),
                    extra_note=f"Bisherige AI-Patches: {ai_patches_used}/{MAX_AI_PATCHES_PER_JOB}"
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
        write_ph_input(ph_in, nq=current_nq, elph=False)
        if os.path.exists(ph_out): os.remove(ph_out)
        phase1_res = execute_ph_phase(is_elph_phase=False)
        if phase1_res != "DONE": return phase1_res

        min_f, stab = "-", "Unbekannt"
        with open(ph_out, 'r') as f:
            freqs = re.findall(r"freq\s+\(\s*\d+\)\s+=\s+([0-9\.\-]+)\s+\[THz\]", f.read())
            if freqs:
                min_f = min(float(x) for x in freqs)
                stab  = "STABIL" if min_f > -0.05 else "INSTABIL"

        if stab == "INSTABIL":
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
        for f in glob.glob(os.path.join(tmp_path, "*.a2Fsave*")): 
            try: os.remove(f)
            except: pass
        for f in glob.glob(os.path.join(tmp_path, "*.dvscf*")):
            try: os.remove(f)
            except: pass
        if os.path.exists(ph_out): os.remove(ph_out)

    write_ph_input(ph_in, nq=current_nq, elph=True)
    print("   ⚛️ PHASE 2: Berechne Elektron-Phonon-Kopplung...")
    return execute_ph_phase(is_elph_phase=True)

# =============================================================================
# 4. HAUPTPROGRAMM
# =============================================================================
def main():
    try:
        print("☁️ Führe initialen Git Pull aus...")
        initial_git_pull()
        
        set_logic_app_state("Enabled")
        print(f"\n\n{'='*40}\n🚀 NEUSTART SMART-PIPELINE ({DEFAULT_CORES} Cores), {datetime.now().strftime('%Y-%m-%d %H:%M')}\n{'='*40}\n")
        
        cleanup_system_memory()

        if os.path.exists(SIGNAL_FILE): os.remove(SIGNAL_FILE)
        if not os.path.exists(INPUTS_DIR): os.makedirs(INPUTS_DIR)
        
        input_files = sorted(glob.glob(os.path.join(INPUTS_DIR, "*.in")))
        send_notification(f"Start: {len(input_files)} Jobs ({DEFAULT_CORES} Cores, AI={'ON' if AI_ENABLED else 'OFF'}).")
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

            crash_type = analyze_crash_reason(scf_out)
            if crash_type == "NON_CONVERGED":
                update_csv(name, "SKIPPED (Non-Conv)")
                continue
            elif crash_type == "DONE":
                print(f"✅ {name} SCF ist fertig.")
            
            try:
                if not os.path.exists(work_dir): os.makedirs(work_dir)
                print(f"\n💎 Job: {name}")
                scf_in = os.path.join(work_dir, "scf.in")
                
                # DOS TRENNUNG
                dos_in = os.path.join(work_dir, "dos.in")
                dos_log = os.path.join(work_dir, "dos.out")
                dos_data = os.path.join(work_dir, f"{name}.dos")
                
                ph_in, ph_out = os.path.join(work_dir, "ph.in"), os.path.join(work_dir, "ph.out")

                if not os.path.exists(scf_in): shutil.copy(input_file, scf_in)

                if not (os.path.exists(scf_out) and "JOB DONE" in open(scf_out, errors='ignore').read()):
                    update_csv(name, "Rechnet SCF...")
                    scf_result = run_scf_block(name, work_dir, scf_in, scf_out)
                    if scf_result != "DONE":
                        git_sync(f"Failed SCF: {name} ({scf_result})")
                        continue

                if analyze_crash_reason(scf_out) != "DONE":
                    git_sync(f"Failed: {name}")
                    continue 

                with open(scf_in, 'r') as f: 
                    match = re.search(r"prefix\s*=\s*['\"]([^'\"]+)['\"]", f.read())
                    prefix = match.group(1) if match else "calc"
                
                # FERMI-SUCHE MIT re.findall UND [-1]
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
                    print("      🧨 FATAL, DOS.x meldet korrupte XML/Wellenfunktionen. Lösche .save und erzwinge SCF-Neustart.")
                    tmp_save_path = os.path.join(work_dir, "tmp")
                    if os.path.exists(tmp_save_path): shutil.rmtree(tmp_save_path, ignore_errors=True)
                    if os.path.exists(scf_out): os.remove(scf_out)
                    if os.path.exists(dos_log): os.remove(dos_log)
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
                    continue

                print(f"   ⚡ Metall (DOS={dos_val:.3f}). Berechne Phononen...")
                update_csv(name, "Rechnet Phononen...", e_fermi, round(dos_val, 4), "JA")
                
                phonon_already_done = (os.path.exists(ph_out) and "JOB DONE" in open(ph_out, errors='ignore').read())

                if phonon_already_done and stability == "STABIL":
                    a2f_files = glob.glob(os.path.join(work_dir, "tmp", "*.a2Fsave*"))
                    if not a2f_files:
                        print("      ⚠️ JOB DONE aber .a2Fsave fehlt -> Starte El-Ph Phase 2.")
                        phonon_already_done = False

                if not phonon_already_done:
                    ph_result = run_phonon_block(
                        name, work_dir, scf_in, scf_out,
                        ph_in, ph_out, e_fermi, dos_val)
                    if ph_result != "DONE": continue
                
                row_data_updated = get_csv_full_info(name)
                stability_updated = row_data_updated.get('Stabilität', '-')
                min_f_updated = row_data_updated.get('Min Freq (THz)', '-')

                if stability_updated == "INSTABIL":
                    continue 

                if stability_updated == "STABIL":
                    q2r_in = os.path.join(work_dir, "q2r.in")
                    q2r_out = os.path.join(work_dir, "q2r.out")
                    matdyn_in = os.path.join(work_dir, "matdyn.in")
                    matdyn_out = os.path.join(work_dir, "matdyn.out")

                    update_csv(name, "Rechnet El-Ph (Q2R)...", e_fermi, round(dos_val, 4), "JA", min_f=min_f_updated, stab=stability_updated)

                    if not (os.path.exists(q2r_out) and "JOB DONE" in open(q2r_out, errors='ignore').read()):
                        print("   4️⃣  Q2R...")
                        with open(q2r_in, "w") as f:
                            f.write(f"&input\n fildyn='{name}.dyn',\n zasr='simple',\n flfrc='{name}.fc',\n la2F=.true.\n/\n")
                        with open(q2r_in, "r") as fi, open(q2r_out, "w") as fo:
                            subprocess.run([Q2R_EXE], stdin=fi, stdout=fo, stderr=subprocess.STDOUT, cwd=work_dir)

                    if not (os.path.exists(q2r_out) and "JOB DONE" in open(q2r_out, errors='ignore').read()):
                        print(f"      ❌ Q2R fehlgeschlagen!")
                        print_error_log(q2r_out, "Q2R ERROR LOG")
                        update_csv(name, "ERROR (Q2R Crash)")
                        git_sync(f"Q2R Crash: {name}")
                        continue

                    update_csv(name, "Rechnet El-Ph (Matdyn)...", e_fermi, round(dos_val, 4), "JA", min_f=min_f_updated, stab=stability_updated)

                    if not (os.path.exists(matdyn_out) and "JOB DONE" in open(matdyn_out, errors='ignore').read()):
                        print("   5️⃣  Matdyn...")
                        with open(matdyn_in, "w") as f:
                            f.write(f"&input\n asr='simple',\n flfrc='{name}.fc',\n flfrq='{name}.freq',\n fildyn='{name}.dyn',\n dos=.true.,\n elph=.true.,\n fildos='{name}.phdos',\n nk1=10, nk2=10, nk3=10\n/\n")
                        with open(matdyn_in, "r") as fi, open(matdyn_out, "w") as fo:
                            subprocess.run([MATDYN_EXE], stdin=fi, stdout=fo, stderr=subprocess.STDOUT, cwd=work_dir)

                    if not (os.path.exists(matdyn_out) and "JOB DONE" in open(matdyn_out, errors='ignore').read()):
                        print(f"      ❌ Matdyn fehlgeschlagen!")
                        print_error_log(matdyn_out, "MATDYN ERROR LOG")
                        update_csv(name, "ERROR (Matdyn Crash)")
                        git_sync(f"Matdyn Crash: {name}")
                        continue

                    lam, wlog, tc = "-", "-", "-"
                    if os.path.exists(matdyn_out):
                        with open(matdyn_out, 'r', errors='ignore') as f:
                            mc = f.read()
                            if "JOB DONE" in mc:
                                ml = re.search(r"lambda\s*=\s*([0-9\.]+)", mc)
                                mw = re.search(r"omega_log\s*=\s*([0-9\.]+)", mc)
                                if ml and mw:
                                    lam = ml.group(1)
                                    wlog = mw.group(1)
                                    tc_v = berechne_tc(wlog, lam)
                                    if tc_v != "-":
                                        tc = round(tc_v, 3)

                    update_csv(name, "Fertig (Metall)", e_fermi, round(dos_val, 4), "JA", min_f=min_f_updated, stab=stability_updated, lam=lam, wlog=wlog, tc=tc)
                    cleanup_heavy_files(work_dir, name)
                    git_sync(f"Fertig: {name} (Tc={tc}K)")

            except Exception as job_err:
                print(f"🚨 Fehler bei Job {name}: {job_err}")
                update_csv(name, f"ERROR (Python: {str(job_err)[:30]})")
                continue 

        send_notification("🎉 Alle Jobs erledigt.")
        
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
        send_notification(f"🚨 KRITISCHER FEHLER: {e} -> Shutdown.")
        
        set_logic_app_state("Disabled")
        print("🛑 Deallokiere VM über Azure CLI nach Crash...")
        deallocate_vm()
        if os.name != 'nt': os.system("sudo shutdown -h now")
        sys.exit()

if __name__ == "__main__":
    main()
import csv
import psutil
import math
import signal
from datetime import datetime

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
# Telegram Token sicher aus Datei lesen (Github Secret Scanning Schutz)
try:
    TELEGRAM_TOKEN = open("/home/marco/.telegram_token").read().strip()
except Exception:
    TELEGRAM_TOKEN = ""
    print("⚠️ Telegram-Token Datei nicht gefunden!")

TELEGRAM_CHAT_ID = "711461437"

LOGIC_APP_NAME = "AutoRestart-Supraleiter"
RESOURCE_GROUP = "Supraleiter-HPC-Knoten_group"
DOS_THRESHOLD = 0.05

DEFAULT_CORES = "4"
SAFE_CORES = "2"
PHASE3_OOM_CORES = "1" 
MEMORY_LIMIT_PERCENT = 88.0
MAX_BFGS_STEPS = 100 
MAX_RETRIES_LEVEL = 3

FORCE_RETRY_LIST = []

WORK_DIR = os.path.dirname(os.path.abspath(__file__))
INPUTS_DIR = os.path.join(WORK_DIR, "Inputs")
PSEUDO_DIR = os.path.join(WORK_DIR, "pseudo")
SIGNAL_FILE = os.path.join(WORK_DIR, "rechnung_fertig.txt")
CSV_FILE = os.path.join(WORK_DIR, "Final_Electronic_Check.csv")

TXT_LOG_FILE = os.path.join(WORK_DIR, "pipeline_output.txt")
BACKUP_LOG_FILE = os.path.join(WORK_DIR, "pipeline_output_backup.txt")

# Korrekte feste Pfade nach dem VM-Update
PW_EXE = "/home/marco/qe-source/bin/pw.x"
PH_EXE = "/home/marco/qe-source/bin/ph.x"
DOS_EXE = "/home/marco/qe-source/bin/dos.x"
Q2R_EXE = "/home/marco/qe-source/bin/q2r.x"
MATDYN_EXE = "/home/marco/qe-source/bin/matdyn.x"

# =============================================================================
# 2. HELFER & GIT & CLEANUP
# =============================================================================
def backup_log_file():
    truncate_log(TXT_LOG_FILE, max_size_mb=1.0)
    if os.path.exists(TXT_LOG_FILE):
        try: shutil.copy(TXT_LOG_FILE, BACKUP_LOG_FILE)
        except: pass

def send_notification(message):
    if not TELEGRAM_TOKEN: return
    try:
        url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
        payload = {"chat_id": TELEGRAM_CHAT_ID, "text": f"🛡️ HPC: {message}"}
        requests.post(url, data=payload, timeout=10)
    except Exception: pass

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

def initial_git_pull():
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    try:
        subprocess.run(["git", "pull", "origin", "main", "--strategy-option=ours", "--no-rebase"], cwd=WORK_DIR, env=env, timeout=60, capture_output=True)
    except Exception as e:
        print(f"⚠️ Initialer Git Pull Fehler: {e}")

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

def update_csv(name, status, e_fermi="-", dos_val="-", is_metal="-", min_f="-", stab="-", lam="-", wlog="-", tc="-"):
    fieldnames = ['Name', 'Status', 'Fermi Energie (eV)', 'DOS @ Fermi', 'Metall?', 'Min Freq (THz)', 'Stabilität', 'Lambda', 'Omega_log (K)', 'Tc (K)', 'Timestamp']
    rows = []
    if os.path.exists(CSV_FILE):
        with open(CSV_FILE, 'r') as f: 
            reader = csv.DictReader(f)
            if reader.fieldnames:
                for ef in reader.fieldnames:
                    if ef not in fieldnames: fieldnames.append(ef)
            rows = list(reader)
    found = False
    for row in rows:
        if row['Name'] == name:
            row.update({'Status': status, 'Timestamp': datetime.now().strftime("%Y-%m-%d %H:%M")})
            if e_fermi != "-": row['Fermi Energie (eV)'] = str(e_fermi)
            if dos_val != "-": row['DOS @ Fermi'] = str(dos_val)
            if is_metal != "-": row['Metall?'] = str(is_metal)
            if min_f != "-": row['Min Freq (THz)'] = str(min_f)
            if stab != "-": row['Stabilität'] = str(stab)
            if lam != "-": row['Lambda'] = str(lam)
            if wlog != "-": row['Omega_log (K)'] = str(wlog)
            if tc != "-": row['Tc (K)'] = str(tc)
            found = True
            break
    if not found:
        new_row = {'Name': name, 'Status': status, 'Fermi Energie (eV)': str(e_fermi), 'DOS @ Fermi': str(dos_val), 'Metall?': str(is_metal), 'Min Freq (THz)': str(min_f), 'Stabilität': str(stab), 'Timestamp': datetime.now().strftime("%Y-%m-%d %H:%M")}
        if lam != "-": new_row['Lambda'] = str(lam)
        if wlog != "-": new_row['Omega_log (K)'] = str(wlog)
        if tc != "-": new_row['Tc (K)'] = str(tc)
        rows.append(new_row)
        
    with open(CSV_FILE, 'w', newline='') as f:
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

def get_scf_cores(scf_out_path, default_cores=4):
    """Liest aus der scf.out aus, mit wie vielen Cores die Rechnung beendet wurde."""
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

    # Löscht den _ph0 / tmp Ordner restlos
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
        if "The maximum number of steps has been reached"  in lines: return "RESTART_NEEDED"
        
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
            
        # --- S-MATRIX / STRUKTUR KOLLAPS CHECK ---
        if "s matrix not positive definite" in lines_lower or "cdiaghg" in lines_lower:
            print("      💥 FATAL: S-Matrix nicht positiv definit (Struktur kollabiert!).")
            return "S_MATRIX_ERROR"
        # -----------------------------------------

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
    if level >= 4: diag = 'cg'; mix = 2; disk = 'low'; msg = "Stufe 4 (cg, mix=2, disk_io='low', 1 Core)"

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

def fix_input_file(input_file, iteration_count=0):
    with open(input_file, 'r') as f: content = f.read()
    corr_path = PSEUDO_DIR.replace("\\", "/") + "/"
    if "pseudo_dir" in content: content = re.sub(r"pseudo_dir\s*=\s*['\"].*['\"]", f"pseudo_dir='{corr_path}'", content)
    else: content = content.replace("&CONTROL", f"&CONTROL\n pseudo_dir='{corr_path}',")

    if "mixing_mode" in content: content = re.sub(r"mixing_mode\s*=\s*['\"][a-zA-Z\-]+['\"]", "mixing_mode='local-TF'", content)
    else: content = content.replace("&ELECTRONS", "&ELECTRONS\n mixing_mode='local-TF',")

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
# 6. SCF-BLOCK OHNE EXTERNE CHECKPOINTS
# =============================================================================
def run_monitored_pw(input_file, output_file, cwd, active_cores):
    fix_input_file(input_file, 0)
    last_git_sync = time.time()

    while True:
        with open(input_file, 'r') as f: content = f.read()
        tmp_dir = os.path.join(cwd, "tmp") 

        if "wf_collect" in content: content = re.sub(r"wf_collect\s*=\s*\.?[a-zA-Z]+\.?", "wf_collect=.true.", content)
        else: content = content.replace("&CONTROL", "&CONTROL\n wf_collect=.true.,")

        prefix_match = re.search(r"prefix\s*=\s*['\"]([^'\"]+)['\"]", content)
        current_prefix = prefix_match.group(1) if prefix_match else "calc"
        xml_path = os.path.join(tmp_dir, f"{current_prefix}.save", "data-file-schema.xml")
        
        mode = 'from_scratch'
        
        # Native QE Restart Logik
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
            
            try:
                while process.poll() is None:
                    time.sleep(5)

                    if time.time() - last_git_sync > 3600:
                        print("      ❤️ Git Heartbeat...")
                        git_sync("Log Update (Heartbeat)")
                        last_git_sync = time.time()

                    try:
                        mem_usage = psutil.virtual_memory().percent
                        if mem_usage > MEMORY_LIMIT_PERCENT:
                            print(f"      ⚠️ RAM NOT-AUS (Python Monitor)!")
                            os.killpg(os.getpgid(process.pid), signal.SIGKILL)
                            return "OOM" 
                    except Exception: pass

                    cur_iter = get_last_iteration(output_file)
                    if cur_iter >= MAX_BFGS_STEPS:
                        print(f"      🛑 Limit erreicht ({cur_iter}/{MAX_BFGS_STEPS} BFGS Schritte). Breche ab.")
                        os.killpg(os.getpgid(process.pid), signal.SIGKILL)
                        return "MAX_STEPS"
                    
                    if cur_iter > 30: fix_input_file(input_file, cur_iter)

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

def run_scf_block(name, work_dir, scf_in, scf_out):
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

    while True:
        force_cg = False
        if os.path.exists(scf_out):
            try:
                with open(scf_out, 'r', errors='ignore') as f:
                    if "eigenvalues not converged" in f.read():
                        force_cg = True
                        print("      ⚠️ Konvergenz-Probleme -> erzwinge CG.")
            except Exception: pass

        apply_oom_settings(scf_in, oom_level, force_cg)
        print(f"   1️⃣  SCF ({current_cores} Cores, OOM-Lvl {oom_level})")
        
        result = run_monitored_pw(scf_in, scf_out, work_dir, current_cores)

        if result == "DONE": return "DONE"
        if result == "MAX_STEPS":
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
            
            labels = {1: "Retrying (OOM Lvl 1, CG)", 2: "Retrying (OOM Lvl 2, DiskIO)", 3: "Retrying (OOM Lvl 3, Mix3)", 4: "Retrying (OOM Lvl 4, 1Core)"}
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

# --- ROBUSTE PHONON WRAPPER OHNE EXTERNE CHECKPOINTS ---
def run_monitored_ph(input_file, output_file, cwd, active_cores):
    last_git_sync = time.time()
    with open(input_file, 'r') as f: content = f.read()
    if os.path.exists(output_file):
        if "recover" not in content: content = content.replace("&INPUTPH", "&INPUTPH\n recover=.true.,")
    
    run_input = input_file + ".run"
    with open(run_input, 'w') as f: f.write(content)
    
    file_mode = 'a' if "recover=.true." in content else 'w'
    cleanup_system_memory()

    with open(run_input, 'r') as f_in, open(output_file, file_mode) as f_out:
        cmd = ["mpirun", "--oversubscribe", "-np", str(active_cores), PH_EXE]
        print(f"      ⚙️ Starte PHONONEN (Cores: {active_cores})...")
        process = subprocess.Popen(cmd, stdin=f_in, stdout=f_out, stderr=subprocess.STDOUT, cwd=cwd, start_new_session=True)
        
        try:
            while process.poll() is None:
                time.sleep(5)
                if time.time() - last_git_sync > 1800:
                    print("      ❤️ Git Heartbeat (Phonon)...")
                    git_sync("Log Update (Phonon Running)")
                    last_git_sync = time.time()
                try:
                    mem_usage = psutil.virtual_memory().percent
                    if mem_usage > MEMORY_LIMIT_PERCENT:
                        print(f"      ⚠️ RAM NOT-AUS (Python Monitor)!")
                        os.killpg(os.getpgid(process.pid), signal.SIGKILL)
                        return "OOM"
                except Exception: pass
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
# 7. PHONON-BLOCK (STRATEGIE A: 2-PHASEN-LOGIK)
# =============================================================================
def run_phonon_block(name, work_dir, scf_in, scf_out, ph_in, ph_out, e_fermi, dos_val):
    with open(scf_in, 'r') as f:
        match  = re.search(r"prefix\s*=\s*['\"]([^'\"]+)['\"]", f.read())
        prefix = match.group(1) if match else "calc"

    def write_ph_input(fname, tr2="1.0d-14", nq="2,2,2", search_sym=True, elph=False):
        nq1, nq2, nq3 = nq.split(",")
        sym_line = " search_sym=.false.,\n" if not search_sym else ""
        elph_lines = " fildvscf='dvscf',\n electron_phonon='interpolated',\n" if elph else ""
        with open(fname, "w") as f:
            f.write(
                f"Phonons\n&INPUTPH\n"
                f" tr2_ph={tr2},\n"
                f" prefix='{prefix}',\n"
                f" outdir='./tmp',\n"
                f" fildyn='{name}.dyn',\n"
                f" ldisp=.true.,\n"
                f"{elph_lines}"
                f"{sym_line}"
                f" nq1={nq1}, nq2={nq2}, nq3={nq3}\n"
                f"/\n"
            )

    def execute_ph_phase(is_elph_phase=False):
        ph_cores = get_scf_cores(scf_out, DEFAULT_CORES)
        print(f"      🧠 Erbe Kernanzahl von SCF, Starte Phase {'2' if is_elph_phase else '1'} mit {ph_cores} Core(s).")
        phonon_attempts = 0

        while phonon_attempts < 3:
            phonon_attempts += 1
            ph_res = run_monitored_ph(ph_in, ph_out, work_dir, ph_cores)
            if ph_res == "DONE": return "DONE"

            phase_name = "El-Ph" if is_elph_phase else "Stabilität"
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
                    tmp_save = os.path.join(work_dir, "tmp")
                    if os.path.exists(tmp_save): shutil.rmtree(tmp_save, ignore_errors=True)
                    if os.path.exists(scf_out): os.remove(scf_out)
                    update_csv(name, "SCF_RESET (WF_Collect)")
                    return "SCF_RESET"

            if crash_reason in ["XML_ERROR"]:
                print("      🧨 XML korrupt -> SCF-Reset.")
                tmp_save = os.path.join(work_dir, "tmp")
                if os.path.exists(tmp_save): shutil.rmtree(tmp_save, ignore_errors=True)
                if os.path.exists(scf_out):  os.remove(scf_out)
                update_csv(name, "SCF_RESET (XML Error)")
                return "SCF_RESET"

            if crash_reason in ["SYMMETRY_ERROR", "FFT_SYMMETRY_ERROR"]:
                print("      🧩 Symmetrie-Problem -> nosym injizieren + SCF-Reset.")
                source_in = os.path.join(INPUTS_DIR, f"{name}.in")
                if os.path.exists(source_in):
                    with open(source_in, 'r') as f: c = f.read()
                    if "nosym" not in c:
                        c = c.replace("&SYSTEM", "&SYSTEM\n nosym=.true.,")
                        with open(source_in, 'w') as f: f.write(c)
                if os.path.exists(work_dir): shutil.rmtree(work_dir, ignore_errors=True)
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
        write_ph_input(ph_in, nq=current_nq, elph=False)
        if os.path.exists(ph_out): os.remove(ph_out)
        phase1_res = execute_ph_phase(is_elph_phase=False)
        if phase1_res != "DONE": return phase1_res

        min_f, stab = "-", "Unbekannt"
        with open(ph_out, 'r') as f:
            freqs = re.findall(r"freq\s+\(\s*\d+\)\s+=\s+([0-9\.\-]+)\s+\[THz\]", f.read())
            if freqs:
                min_f = min(float(x) for x in freqs)
                stab  = "STABIL" if min_f > -0.05 else "INSTABIL"

        if stab == "INSTABIL":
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
        for f in glob.glob(os.path.join(tmp_path, "*.a2Fsave*")): 
            try: os.remove(f)
            except: pass
        for f in glob.glob(os.path.join(tmp_path, "*.dvscf*")):
            try: os.remove(f)
            except: pass
        if os.path.exists(ph_out): os.remove(ph_out)

    write_ph_input(ph_in, nq=current_nq, elph=True)
    print("   ⚛️ PHASE 2: Berechne Elektron-Phonon-Kopplung...")
    return execute_ph_phase(is_elph_phase=True)

# =============================================================================
# 4. HAUPTPROGRAMM
# =============================================================================
def main():
    try:
        print("☁️ Führe initialen Git Pull aus...")
        initial_git_pull()
        
        set_logic_app_state("Enabled")
        print(f"\n\n{'='*40}\n🚀 NEUSTART SMART-PIPELINE, {datetime.now().strftime('%Y-%m-%d %H:%M')}\n{'='*40}\n")
        
        cleanup_system_memory()

        if os.path.exists(SIGNAL_FILE): os.remove(SIGNAL_FILE)
        if not os.path.exists(INPUTS_DIR): os.makedirs(INPUTS_DIR)
        
        input_files = sorted(glob.glob(os.path.join(INPUTS_DIR, "*.in")))
        send_notification(f"Start: {len(input_files)} Jobs.")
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

            crash_type = analyze_crash_reason(scf_out)
            if crash_type == "NON_CONVERGED":
                update_csv(name, "SKIPPED (Non-Conv)")
                continue
            elif crash_type == "DONE":
                print(f"✅ {name} SCF ist fertig.")
            
            try:
                if not os.path.exists(work_dir): os.makedirs(work_dir)
                print(f"\n💎 Job: {name}")
                scf_in = os.path.join(work_dir, "scf.in")
                
                # DOS TRENNUNG
                dos_in = os.path.join(work_dir, "dos.in")
                dos_log = os.path.join(work_dir, "dos.out")
                dos_data = os.path.join(work_dir, f"{name}.dos")
                
                ph_in, ph_out = os.path.join(work_dir, "ph.in"), os.path.join(work_dir, "ph.out")

                if not os.path.exists(scf_in): shutil.copy(input_file, scf_in)

                if not (os.path.exists(scf_out) and "JOB DONE" in open(scf_out, errors='ignore').read()):
                    update_csv(name, "Rechnet SCF...")
                    scf_result = run_scf_block(name, work_dir, scf_in, scf_out)
                    if scf_result != "DONE":
                        git_sync(f"Failed SCF: {name} ({scf_result})")
                        continue

                if analyze_crash_reason(scf_out) != "DONE":
                    git_sync(f"Failed: {name}")
                    continue 

                with open(scf_in, 'r') as f: 
                    match = re.search(r"prefix\s*=\s*['\"]([^'\"]+)['\"]", f.read())
                    prefix = match.group(1) if match else "calc"
                
                # FERMI-SUCHE MIT re.findall UND [-1]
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
                    print("      🧨 FATAL, DOS.x meldet korrupte XML/Wellenfunktionen. Lösche .save und erzwinge SCF-Neustart.")
                    tmp_save_path = os.path.join(work_dir, "tmp")
                    if os.path.exists(tmp_save_path): shutil.rmtree(tmp_save_path, ignore_errors=True)
                    if os.path.exists(scf_out): os.remove(scf_out)
                    if os.path.exists(dos_log): os.remove(dos_log)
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
                    continue

                print(f"   ⚡ Metall (DOS={dos_val:.3f}). Berechne Phononen...")
                update_csv(name, "Rechnet Phononen...", e_fermi, round(dos_val, 4), "JA")
                
                phonon_already_done = (os.path.exists(ph_out) and "JOB DONE" in open(ph_out, errors='ignore').read())

                if phonon_already_done and stability == "STABIL":
                    a2f_files = glob.glob(os.path.join(work_dir, "tmp", "*.a2Fsave*"))
                    if not a2f_files:
                        print("      ⚠️ JOB DONE aber .a2Fsave fehlt -> Starte El-Ph Phase 2.")
                        phonon_already_done = False

                if not phonon_already_done:
                    ph_result = run_phonon_block(
                        name, work_dir, scf_in, scf_out,
                        ph_in, ph_out, e_fermi, dos_val)
                    if ph_result != "DONE": continue
                
                row_data_updated = get_csv_full_info(name)
                stability_updated = row_data_updated.get('Stabilität', '-')
                min_f_updated = row_data_updated.get('Min Freq (THz)', '-')

                if stability_updated == "INSTABIL":
                    continue 

                if stability_updated == "STABIL":
                    q2r_in = os.path.join(work_dir, "q2r.in")
                    q2r_out = os.path.join(work_dir, "q2r.out")
                    matdyn_in = os.path.join(work_dir, "matdyn.in")
                    matdyn_out = os.path.join(work_dir, "matdyn.out")

                    update_csv(name, "Rechnet El-Ph (Q2R)...", e_fermi, round(dos_val, 4), "JA", min_f=min_f_updated, stab=stability_updated)

                    if not (os.path.exists(q2r_out) and "JOB DONE" in open(q2r_out, errors='ignore').read()):
                        print("   4️⃣  Q2R...")
                        with open(q2r_in, "w") as f:
                            f.write(f"&input\n fildyn='{name}.dyn',\n zasr='simple',\n flfrc='{name}.fc',\n la2F=.true.\n/\n")
                        with open(q2r_in, "r") as fi, open(q2r_out, "w") as fo:
                            subprocess.run([Q2R_EXE], stdin=fi, stdout=fo, stderr=subprocess.STDOUT, cwd=work_dir)

                    if not (os.path.exists(q2r_out) and "JOB DONE" in open(q2r_out, errors='ignore').read()):
                        print(f"      ❌ Q2R fehlgeschlagen!")
                        print_error_log(q2r_out, "Q2R ERROR LOG")
                        update_csv(name, "ERROR (Q2R Crash)")
                        git_sync(f"Q2R Crash: {name}")
                        continue

                    update_csv(name, "Rechnet El-Ph (Matdyn)...", e_fermi, round(dos_val, 4), "JA", min_f=min_f_updated, stab=stability_updated)

                    if not (os.path.exists(matdyn_out) and "JOB DONE" in open(matdyn_out, errors='ignore').read()):
                        print("   5️⃣  Matdyn...")
                        with open(matdyn_in, "w") as f:
                            f.write(f"&input\n asr='simple',\n flfrc='{name}.fc',\n flfrq='{name}.freq',\n fildyn='{name}.dyn',\n dos=.true.,\n elph=.true.,\n fildos='{name}.phdos',\n nk1=10, nk2=10, nk3=10\n/\n")
                        with open(matdyn_in, "r") as fi, open(matdyn_out, "w") as fo:
                            subprocess.run([MATDYN_EXE], stdin=fi, stdout=fo, stderr=subprocess.STDOUT, cwd=work_dir)

                    if not (os.path.exists(matdyn_out) and "JOB DONE" in open(matdyn_out, errors='ignore').read()):
                        print(f"      ❌ Matdyn fehlgeschlagen!")
                        print_error_log(matdyn_out, "MATDYN ERROR LOG")
                        update_csv(name, "ERROR (Matdyn Crash)")
                        git_sync(f"Matdyn Crash: {name}")
                        continue

                    lam, wlog, tc = "-", "-", "-"
                    if os.path.exists(matdyn_out):
                        with open(matdyn_out, 'r', errors='ignore') as f:
                            mc = f.read()
                            if "JOB DONE" in mc:
                                ml = re.search(r"lambda\s*=\s*([0-9\.]+)", mc)
                                mw = re.search(r"omega_log\s*=\s*([0-9\.]+)", mc)
                                if ml and mw:
                                    lam = ml.group(1)
                                    wlog = mw.group(1)
                                    tc_v = berechne_tc(wlog, lam)
                                    if tc_v != "-":
                                        tc = round(tc_v, 3)

                    update_csv(name, "Fertig (Metall)", e_fermi, round(dos_val, 4), "JA", min_f=min_f_updated, stab=stability_updated, lam=lam, wlog=wlog, tc=tc)
                    cleanup_heavy_files(work_dir, name)
                    git_sync(f"Fertig: {name} (Tc={tc}K)")

            except Exception as job_err:
                print(f"🚨 Fehler bei Job {name}: {job_err}")
                update_csv(name, f"ERROR (Python: {str(job_err)[:30]})")
                continue 

        send_notification("🎉 Alle Jobs erledigt.")
        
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
        send_notification(f"🚨 KRITISCHER FEHLER: {e} -> Shutdown.")
        
        set_logic_app_state("Disabled")
        print("🛑 Deallokiere VM über Azure CLI nach Crash...")
        deallocate_vm()
        if os.name != 'nt': os.system("sudo shutdown -h now")
        sys.exit()

if __name__ == "__main__":
    main()