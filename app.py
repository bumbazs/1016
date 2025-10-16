"""
Flask serveris - IT Dashboard with WordPress Integration & Cache
"""
from flask import Flask, render_template, request, jsonify, send_from_directory
from pathlib import Path
import asyncio
import threading
import uuid
from datetime import datetime
import requests
import time
import subprocess
import google.generativeai as genai

from modules import ExcelReader, ScreenshotCapture, PingMonitor, ProcessChecker
from config import NETWORK, VNC, FILES, WORDPRESS
genai.configure(api_key="AIzaSyBkVuzAEzn_rSbbOZhz6j3AWMCqLWP0YMc")

app = Flask(__name__)
app.config['SECRET_KEY'] = 'your-secret-key-here'

# Moduliai
excel_reader = ExcelReader(FILES["excel_file"])
screenshot_capture = ScreenshotCapture(
    vncsnapshot_exe=VNC["snapshot_exe"],
    password_file=VNC["password_file"],
    screenshot_dir=FILES["screenshot_dir"],
    timeout=NETWORK["screenshot_timeout"],
)
process_checker = ProcessChecker(psexec_path=r"C:\psexec\PsExec.exe")

# Active sessions
active_sessions = {}
sessions_lock = threading.Lock()

# Cache for pharmacy data
pharmacy_cache = {}
cache_lock = threading.Lock()

def load_pharmacy_cache():
    """Load all pharmacies into cache from WordPress API"""
    global pharmacy_cache
    
    try:
        username = WORDPRESS.get('username', 'dovydas.bumbulis')
        password = WORDPRESS.get('password', 'Naujakuriu22')
        
        print("🔄 Loading pharmacy cache from WordPress...")
        
        all_pharmacies = []
        page = 1
        per_page = 100
        
        while True:
            url = f"{WORDPRESS['api_url']}?per_page={per_page}&page={page}"
            response = requests.get(
                url,
                auth=(username, password),
                timeout=10
            )
            
            if response.status_code == 200:
                data = response.json()
                if not data:
                    break
                
                all_pharmacies.extend(data)
                print(f"   ✓ Page {page}: {len(data)} pharmacies")
                
                if len(data) < per_page:
                    break
                    
                page += 1
            else:
                print(f"⚠️ Failed to load page {page}: {response.status_code}")
                break
        
        # Build cache
        new_cache = {}
        for item in all_pharmacies:
            title = item.get('title', {}).get('rendered', '')
            slug = item.get('slug', '')
            
            if title:
                new_cache[title] = item
            if slug:
                new_cache[slug] = item
        
        with cache_lock:
            pharmacy_cache = new_cache
        
        print(f"✅ Cached {len(all_pharmacies)} pharmacies")
        return True
        
    except Exception as e:
        print(f"💥 Cache loading error: {e}")
        import traceback
        traceback.print_exc()
        return False

def auto_refresh_cache():
    """Auto-refresh cache every 30 minutes"""
    while True:
        time.sleep(1800)
        print("🔄 Auto-refreshing pharmacy cache...")
        load_pharmacy_cache()

# Load cache on startup
load_pharmacy_cache()

# Start auto-refresh thread
cache_refresh_thread = threading.Thread(target=auto_refresh_cache, daemon=True)
cache_refresh_thread.start()

def get_pharmacy_info_from_wordpress(pharmacy_code: str):
    """Gauna vaistinės informaciją iš cache"""
    try:
        code = pharmacy_code.replace('F', '').replace('f', '')
        
        with cache_lock:
            pharmacy = pharmacy_cache.get(code)
        
        if pharmacy:
            meta = pharmacy.get('meta_fields', {})
            title = pharmacy.get('title', {}).get('rendered', code)
            print(f"✅ Found in cache: {title}")
            
            return {
                'pharmacy_code': title,
                'adresas': meta.get('adresas', 'N/A'),
                'telefonas': meta.get('telefono_numeris', 'N/A'),
                'darbo_laikas_i_v': meta.get('darbo_laikas_i_v', 'N/A'),
                'darbo_laikas_vi': meta.get('darbo_laikas_vi', 'N/A'),
                'darbo_laikas_vii': meta.get('darbo_laikas_vii', 'N/A'),
                'wordpress_url': f"{WORDPRESS['base_url']}{code}/"
            }
        else:
            print(f"⚠️ Not found in cache: {code}")
            
    except Exception as e:
        print(f"💥 Exception getting pharmacy info: {e}")
    
    return {
        'pharmacy_code': pharmacy_code,
        'adresas': 'N/A',
        'telefonas': 'N/A',
        'darbo_laikas_i_v': 'N/A',
        'darbo_laikas_vi': 'N/A',
        'darbo_laikas_vii': 'N/A',
        'wordpress_url': f"{WORDPRESS['base_url']}{pharmacy_code}/"
    }

@app.route("/")
def index():
    """Pagrindinis puslapis"""
    return render_template("index.html")

@app.route("/api/search", methods=["POST"])
def api_search():
    """Paieškos API endpoint"""
    data = request.get_json()
    query = data.get("query", "").strip()
    
    if not query:
        return jsonify({"ok": False, "error": "Įrašykite vaistinės kodą"}), 400
    
    if not excel_reader.load_data():
        return jsonify({"ok": False, "error": "Nepavyko užkrauti Excel failo"}), 500
    
    computers = excel_reader.search_pharmacy(query)
    
    if not computers:
        return jsonify({"ok": False, "error": f"Nerasta kompiuterių vaistinėje {query}"}), 404
    
    pharmacy_info = get_pharmacy_info_from_wordpress(query)
    
    session_id = str(uuid.uuid4())
    
    with sessions_lock:
        screenshot_capture.cleanup_all()
        
        monitor = PingMonitor(
            interval=NETWORK["ping_interval"],
            timeout=NETWORK["ping_timeout"],
        )
        
        for computer in computers:
            monitor.add_host(computer["hostname"], computer["ip"])
        
        monitor.start()
        
        active_sessions[session_id] = {
            "computers": computers,
            "monitor": monitor,
            "screenshots": {},
            "created_at": datetime.now(),
            "pharmacy_info": pharmacy_info,
        }
    
    threading.Thread(
        target=_capture_screenshots_sync,
        args=(session_id,),
        daemon=True
    ).start()
    
    return jsonify({
        "ok": True,
        "session_id": session_id,
        "computers": computers,
        "pharmacy_info": pharmacy_info,
    })

@app.route("/api/status/<session_id>", methods=["GET"])
def api_status(session_id):
    """Grąžina session būseną (ping, screenshot)"""
    with sessions_lock:
        session = active_sessions.get(session_id)
        
        if not session:
            return jsonify({"ok": False, "error": "Session not found"}), 404
        
        monitor = session["monitor"]
        screenshots = session["screenshots"]
        
        statuses = monitor.get_all_statuses()
        
        for ip, status_data in statuses.items():
            status_data["screenshot"] = screenshots.get(ip)
        
        return jsonify({
            "ok": True,
            "statuses": statuses,
        })

@app.route("/api/processes/<session_id>/<ip>", methods=["GET"])
def api_processes(session_id, ip):
    """Tikrina procesus konkrečiam kompiuteriui"""
    with sessions_lock:
        session = active_sessions.get(session_id)
        
        if not session:
            return jsonify({"ok": False, "error": "Session not found"}), 404
        
        computer = None
        for comp in session["computers"]:
            if comp["ip"] == ip:
                computer = comp
                break
        
        if not computer:
            return jsonify({"ok": False, "error": "Computer not found"}), 404
    
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    processes = loop.run_until_complete(process_checker.check_processes(computer["hostname"], ip))
    loop.close()
    
    return jsonify({
        "ok": True,
        "processes": processes
    })

@app.route("/api/cleanup/<session_id>", methods=["POST"])
def api_cleanup(session_id):
    """Išvalo session"""
    with sessions_lock:
        session = active_sessions.get(session_id)
        
        if session:
            monitor = session["monitor"]
            monitor.stop()
            
            for filename in session["screenshots"].values():
                if filename:
                    screenshot_capture.cleanup_screenshot(filename)
            
            del active_sessions[session_id]
    
    return jsonify({"ok": True})

@app.route("/api/refresh-cache", methods=["POST"])
def api_refresh_cache():
    """Manually refresh WordPress cache"""
    success = load_pharmacy_cache()
    return jsonify({
        "ok": success,
        "message": "Cache refreshed successfully" if success else "Failed to refresh cache"
    })

@app.route("/api/vnc/connect", methods=["POST"])
def api_vnc_connect():
    """Launch TightVNC viewer"""
    try:
        data = request.get_json()
        hostname = data.get("hostname", "")
        ip = data.get("ip", "")
        
        if not ip:
            return jsonify({"ok": False, "error": "IP address required"}), 400
        
        vnc_viewer_path = r"C:\Program Files\TightVNC\tvnviewer.exe"
        
        if not Path(vnc_viewer_path).exists():
            return jsonify({
                "ok": False, 
                "error": f"TightVNC not found at {vnc_viewer_path}"
            }), 404
        
        vnc_password = "751224"
        arguments = f"-host={ip} -password={vnc_password}"
        
        print(f"🔌 Launching TightVNC for {hostname} ({ip})")
        
        process = subprocess.Popen(
            [vnc_viewer_path] + arguments.split(),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE
        )
        
        return jsonify({
            "ok": True,
            "message": f"Connected to {hostname} ({ip})",
            "pid": process.pid
        })
        
    except Exception as e:
        print(f"💥 VNC connection error: {e}")
        import traceback
        traceback.print_exc()
        return jsonify({
            "ok": False,
            "error": str(e)
        }), 500

@app.route("/api/camera-passwords", methods=["POST"])
def api_camera_passwords():
    """Get camera passwords from remote computer"""
    try:
        data = request.get_json()
        hostname = data.get("hostname", "").strip()
        
        if not hostname:
            return jsonify({"ok": False, "error": "Hostname required"}), 400
        
        psexec_path = r"C:\psexec\psexec.exe"
        if not Path(psexec_path).exists():
            return jsonify({"ok": False, "error": "PsExec not found"}), 404
        
        registry_base = "SOFTWARE\\WOW6432Node\\DlinkViewCam\\MainConsole\\IPCamera\\"
        results = []
        
        print(f"🔍 Checking camera passwords on: {hostname}")
        
        for i in range(8):
            key_path = f"{registry_base}IPCam{i:02d}"
            
            # Build command
            cmd = [
                psexec_path,
                "-s",
                f"\\\\{hostname}",
                "reg",
                "query",
                f"HKLM\\{key_path}",
                "/v",
                "Password"
            ]
            
            print(f"  📹 Checking camera {i+1}...")
            
            try:
                proc = subprocess.run(
                    cmd,
                    capture_output=True,
                    text=True,
                    timeout=15,
                    creationflags=subprocess.CREATE_NO_WINDOW if hasattr(subprocess, 'CREATE_NO_WINDOW') else 0
                )
                
                output = proc.stdout
                
                # Debug output
                print(f"    Exit code: {proc.returncode}")
                if proc.returncode == 0:
                    print(f"    Output: {output[:100]}...")
                
                if proc.returncode == 0 and output:
                    # Parse registry output
                    for line in output.split('\n'):
                        if 'Password' in line and 'REG_SZ' in line:
                            # Split by whitespace and get last part
                            parts = line.split()
                            if len(parts) >= 3:
                                # Find REG_SZ index and get value after it
                                try:
                                    reg_index = parts.index('REG_SZ')
                                    if reg_index + 1 < len(parts):
                                        password = parts[reg_index + 1]
                                        results.append(f"KAMERA {i + 1}: {password}")
                                        print(f"    ✅ Found password: {password}")
                                        break
                                except ValueError:
                                    # REG_SZ not in parts, try last element
                                    password = parts[-1]
                                    results.append(f"KAMERA {i + 1}: {password}")
                                    print(f"    ✅ Found password: {password}")
                                    break
                else:
                    if proc.returncode == 1:
                        print(f"    ⚠️ Camera {i+1} not found in registry")
                    
            except subprocess.TimeoutExpired:
                print(f"    ⏱️ Timeout checking camera {i+1}")
                continue
            except Exception as e:
                print(f"    ❌ Error checking camera {i+1}: {e}")
                continue
        
        if results:
            print(f"✅ Total cameras found: {len(results)}")
            return jsonify({
                "ok": True,
                "results": "\n".join(results)
            })
        else:
            print(f"⚠️ No cameras found on {hostname}")
            return jsonify({
                "ok": True,
                "results": f"Nepavyko rasti kamerų kompiuteryje '{hostname}'.\n\nPatikrinkite:\n- Ar kompiuteris įjungtas ir pasiekiamas\n- Ar įdiegta DlinkViewCam programa\n- Ar kompiuterio pavadinimas teisingas"
            })
            
    except Exception as e:
        print(f"💥 Camera password error: {e}")
        import traceback
        traceback.print_exc()
        return jsonify({
            "ok": False,
            "error": str(e)
        }), 500

@app.route("/api/computers", methods=["GET"])
def api_computers():
    """Return all computers for autocomplete"""
    if not excel_reader.load_data():
        return jsonify({"ok": False, "error": "Failed to load Excel"}), 500
    
    # Get all computers with PAJAM or VEDEJA in hostname
    all_computers = []
    if excel_reader.df is not None:
        for _, row in excel_reader.df.iterrows():
            hostname = str(row.iloc[0]) if len(row) > 0 else ""
            if 'PAJAM' in hostname.upper() or 'VEDEJA' in hostname.upper():
                all_computers.append(hostname)
    
    return jsonify({
        "ok": True,
        "computers": all_computers
    })

@app.route("/screenshots/<filename>")
def serve_screenshot(filename):
    """Grąžina screenshot failą"""
    return send_from_directory(FILES["screenshot_dir"], filename)

def _capture_screenshots_sync(session_id: str):
    """Užfiksuoja screenshot'us (sync wrapper for async)"""
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    loop.run_until_complete(_capture_screenshots_async(session_id))
    loop.close()

async def _capture_screenshots_async(session_id: str):
    """Užfiksuoja visų kompiuterių screenshot'us"""
    with sessions_lock:
        session = active_sessions.get(session_id)
        if not session:
            return
        
        computers = session["computers"]
    
    tasks = []
    for computer in computers:
        task = _capture_one_screenshot(session_id, computer)
        tasks.append(task)
    
    await asyncio.gather(*tasks)

async def _capture_one_screenshot(session_id: str, computer: dict):
    """Užfiksuoja vieno kompiuterio screenshot"""
    hostname = computer["hostname"]
    ip = computer["ip"]
    
    filename = await screenshot_capture.capture(
        hostname=hostname,
        ip=ip,
        port=VNC["port"],
    )
    
    if filename:
        with sessions_lock:
            session = active_sessions.get(session_id)
            if session:
                session["screenshots"][ip] = filename

def cleanup_old_sessions():
    """Išvalo senas sessions kas 30 min"""
    while True:
        time.sleep(1800)
        
        with sessions_lock:
            now = datetime.now()
            to_remove = []
            
            for session_id, session in active_sessions.items():
                age = (now - session["created_at"]).total_seconds()
                if age > 3600:
                    session["monitor"].stop()
                    for filename in session["screenshots"].values():
                        if filename:
                            screenshot_capture.cleanup_screenshot(filename)
                    to_remove.append(session_id)
            
            for session_id in to_remove:
                del active_sessions[session_id]

cleanup_thread = threading.Thread(target=cleanup_old_sessions, daemon=True)
cleanup_thread.start()

"""
Plugin API Routes - Add these to your app.py
"""
import json
import os
import shutil

# Plugin storage file
PLUGINS_FILE = "plugins_config.json"

def load_plugins_config():
    """Load plugins configuration from file"""
    if os.path.exists(PLUGINS_FILE):
        with open(PLUGINS_FILE, 'r', encoding='utf-8') as f:
            return json.load(f)
    return []

def save_plugins_config(plugins):
    """Save plugins configuration to file"""
    with open(PLUGINS_FILE, 'w', encoding='utf-8') as f:
        json.dump(plugins, f, indent=2, ensure_ascii=False)

@app.route("/api/plugins/list", methods=["GET"])
def api_plugins_list():
    """Get list of all plugins"""
    try:
        plugins = load_plugins_config()
        return jsonify({
            "ok": True,
            "plugins": plugins
        })
    except Exception as e:
        print(f"Error loading plugins: {e}")
        return jsonify({
            "ok": False,
            "error": str(e)
        }), 500

# Pakeiskite esamus plugin API route'us app.py faile šiais:

@app.route("/api/plugins/create", methods=["POST"])
def api_plugins_create():
    """Create a new plugin"""
    try:
        data = request.get_json()
        plugin_id = data.get('id', '').strip()
        plugin_name = data.get('name', '').strip()
        plugin_icon = data.get('icon', '📦').strip()
        plugin_description = data.get('description', '').strip()
        show_in_sidebar = data.get('show_in_sidebar', True)
        
        if not plugin_id or not plugin_name:
            return jsonify({
                "ok": False,
                "error": "ID ir pavadinimas privalomi"
            }), 400
        
        # Load existing plugins
        plugins = load_plugins_config()
        
        # Check if plugin already exists
        if any(p['id'] == plugin_id for p in plugins):
            return jsonify({
                "ok": False,
                "error": f"Plugin su ID '{plugin_id}' jau egzistuoja"
            }), 400
        
        # Create plugin directory structure
        plugin_dir = Path(f"plugins/{plugin_id}")
        plugin_dir.mkdir(parents=True, exist_ok=True)
        
        # Create subdirectories
        (plugin_dir / "static" / "css").mkdir(parents=True, exist_ok=True)
        (plugin_dir / "static" / "js").mkdir(parents=True, exist_ok=True)
        (plugin_dir / "templates").mkdir(parents=True, exist_ok=True)
        
        # Create __init__.py
        init_content = f'''"""
{plugin_name} Plugin
"""

PLUGIN_INFO = {{
    "name": "{plugin_name}",
    "icon": "{plugin_icon}",
    "version": "1.0.0",
    "description": "{plugin_description}",
    "enabled": True,
    "show_in_sidebar": {show_in_sidebar},
    "order": {len(plugins) + 1},
}}
'''
        with open(plugin_dir / "__init__.py", 'w', encoding='utf-8') as f:
            f.write(init_content)
        
        # Create routes.py template
        routes_content = f'''"""
{plugin_name} Routes
"""
from flask import Blueprint, render_template, jsonify

{plugin_id}_bp = Blueprint('{plugin_id}', __name__, 
                          url_prefix='/plugins/{plugin_id}',
                          static_folder='static',
                          template_folder='templates')

@{plugin_id}_bp.route('/')
def index():
    return render_template('{plugin_id}/view.html')

@{plugin_id}_bp.route('/api/data')
def api_data():
    return jsonify({{
        "ok": True,
        "message": "Hello from {plugin_name}!"
    }})
'''
        with open(plugin_dir / "routes.py", 'w', encoding='utf-8') as f:
            f.write(routes_content)
        
        # Create default CSS
        css_content = f'''/* {plugin_name} Styles */

.{plugin_id}-container {{
    padding: 2rem;
    max-width: 1200px;
    margin: 0 auto;
}}

.{plugin_id}-title {{
    font-size: 32px;
    font-weight: 800;
    margin-bottom: 2rem;
}}
'''
        with open(plugin_dir / "static" / "css" / "style.css", 'w', encoding='utf-8') as f:
            f.write(css_content)
        
        # Create default JS
        js_content = f'''/**
 * {plugin_name} JavaScript
 */

// Activation function
window.activate_{plugin_id} = function() {{
    console.log('Activating {plugin_name}...');
    
    // Hide all views
    document.querySelectorAll('.view').forEach(view => {{
        view.classList.remove('active');
    }});
    
    // Show this plugin's view
    let view = document.getElementById('{plugin_id}View');
    if (!view) {{
        view = document.createElement('div');
        view.id = '{plugin_id}View';
        view.className = 'view plugin-view';
        view.innerHTML = `
            <div class="{plugin_id}-container">
                <h1 class="{plugin_id}-title">{plugin_icon} {plugin_name}</h1>
                <p>Plugin veikia! Redaguokite plugins/{plugin_id}/static/js/main.js failą.</p>
            </div>
        `;
        document.querySelector('.app-main').appendChild(view);
    }}
    
    view.classList.add('active');
}};

console.log('✅ {plugin_name} plugin loaded');
'''
        with open(plugin_dir / "static" / "js" / "main.js", 'w', encoding='utf-8') as f:
            f.write(js_content)
        
        # Create default HTML template
        html_content = f'''<!DOCTYPE html>
<html lang="lt">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>{plugin_name}</title>
</head>
<body>
    <div class="{plugin_id}-container">
        <h1>{plugin_icon} {plugin_name}</h1>
        <p>Čia galite redaguoti savo plugin'o turinį.</p>
    </div>
</body>
</html>
'''
        with open(plugin_dir / "templates" / "view.html", 'w', encoding='utf-8') as f:
            f.write(html_content)
        
        # Add plugin to config
        new_plugin = {
            "id": plugin_id,
            "name": plugin_name,
            "icon": plugin_icon,
            "description": plugin_description,
            "version": "1.0.0",
            "enabled": True,
            "show_in_sidebar": show_in_sidebar,
            "order": len(plugins) + 1,
            "css_file": "style.css",
            "js_file": "main.js",
            "routes": ["/", "/api/data"]
        }
        
        plugins.append(new_plugin)
        save_plugins_config(plugins)
        
        print(f"✅ Created plugin: {plugin_name}")
        
        return jsonify({
            "ok": True,
            "plugin": new_plugin
        })
        
    except Exception as e:
        print(f"Error creating plugin: {e}")
        import traceback
        traceback.print_exc()
        return jsonify({
            "ok": False,
            "error": str(e)
        }), 500

@app.route("/api/plugins/<plugin_id>/sidebar", methods=["POST"])
def api_plugins_sidebar(plugin_id):
    """Toggle plugin sidebar visibility"""
    try:
        data = request.get_json()
        show_in_sidebar = data.get('show_in_sidebar', True)
        
        plugins = load_plugins_config()
        
        for plugin in plugins:
            if plugin['id'] == plugin_id:
                plugin['show_in_sidebar'] = show_in_sidebar
                save_plugins_config(plugins)
                
                return jsonify({
                    "ok": True,
                    "show_in_sidebar": show_in_sidebar
                })
        
        return jsonify({
            "ok": False,
            "error": "Plugin not found"
        }), 404
        
    except Exception as e:
        print(f"Error toggling sidebar visibility: {e}")
        return jsonify({
            "ok": False,
            "error": str(e)
        }), 500
        
from threading import Thread

@app.route("/api/transfer-pagalba", methods=["POST"])
def api_transfer_pagalba():
    """Transfer pagalba.exe in background"""
    try:
        data = request.get_json()
        hostname = data.get("hostname", "").strip()
        ip = data.get("ip", "").strip()
        
        if not hostname or not ip:
            return jsonify({
                "ok": False,
                "error": "Hostname ir IP privalomi"
            }), 400
        
        # Paleidžiame background thread
        thread = Thread(target=transfer_pagalba_background, args=(hostname, ip))
        thread.daemon = True
        thread.start()
        
        # Iškart grąžiname atsakymą
        return jsonify({
            "ok": True,
            "message": "Perkėlimas pradėtas"
        })
        
    except Exception as e:
        print(f"💥 Transfer error: {e}")
        return jsonify({
            "ok": False,
            "error": str(e)
        }), 500

def transfer_pagalba_background(hostname, ip):
    """Background function to transfer file"""
    try:
        username = hostname.split('-')[0] if '-' in hostname else hostname
        source_file = r"\\192.168.0.6\Diskai\IT\Dovis\MICROVNC\PAGALBA NAUJA v2.exe"
        dest_path = f"\\\\{hostname}\\c$\\Users\\{username}\\Desktop"
        dest_file = f"{dest_path}\\PAGALBA NAUJA v2.exe"
        
        print(f"📁 Background transfer to {hostname}")
        
        from pathlib import Path
        Path(dest_path).mkdir(parents=True, exist_ok=True)
        
        import shutil
        shutil.copy2(source_file, dest_file)
        
        print(f"✅ Successfully transferred to {hostname}")
        
    except Exception as e:
        print(f"❌ Background transfer error for {hostname}: {e}")
        
        print(f"📁 Transferring pagalba.exe to {hostname}")
        print(f"   Source: {source_file}")
        print(f"   Destination: {dest_file}")
        
        # Check if source exists
        if not Path(source_file).exists():
            return jsonify({
                "ok": False,
                "error": f"Šaltinio failas nerastas: {source_file}"
            }), 404
        
        # Create destination directory if needed
        try:
            Path(dest_path).mkdir(parents=True, exist_ok=True)
        except Exception as e:
            print(f"⚠️ Could not create directory: {e}")
        
        # Copy file
        try:
            import shutil
            shutil.copy2(source_file, dest_file)
            
            return jsonify({
                "ok": True,
                "message": f"Failas sėkmingai perkeltas į {hostname}"
            })
            
        except PermissionError:
            return jsonify({
                "ok": False,
                "error": f"Prieigos klaida. Patikrinkite, ar turite teises į {hostname}"
            }), 403
        except Exception as e:
            return jsonify({
                "ok": False,
                "error": f"Kopijavimo klaida: {str(e)}"
            }), 500
            
    except Exception as e:
        print(f"💥 Transfer error: {e}")
        import traceback
        traceback.print_exc()
        return jsonify({
            "ok": False,
            "error": str(e)
        }), 500        
        
@app.route("/api/plugins/<plugin_id>/icon", methods=["POST"])
def api_plugins_icon(plugin_id):
    """Update plugin icon"""
    try:
        data = request.get_json()
        new_icon = data.get('icon', '').strip()
        
        if not new_icon:
            return jsonify({
                "ok": False,
                "error": "Icon required"
            }), 400
        
        plugins = load_plugins_config()
        
        for plugin in plugins:
            if plugin['id'] == plugin_id:
                plugin['icon'] = new_icon
                save_plugins_config(plugins)
                
                # Update __init__.py
                init_file = Path(f'plugins/{plugin_id}/__init__.py')
                if init_file.exists():
                    content = init_file.read_text(encoding='utf-8')
                    import re
                    content = re.sub(
                        r'"icon":\s*"[^"]*"',
                        f'"icon": "{new_icon}"',
                        content
                    )
                    init_file.write_text(content, encoding='utf-8')
                
                return jsonify({
                    "ok": True,
                    "icon": new_icon
                })
        
        return jsonify({
            "ok": False,
            "error": "Plugin not found"
        }), 404
        
    except Exception as e:
        print(f"Error updating icon: {e}")
        return jsonify({
            "ok": False,
            "error": str(e)
        }), 500

@app.route("/api/plugins/<plugin_id>/toggle", methods=["POST"])
def api_plugins_toggle(plugin_id):
    """Toggle plugin enabled state"""
    try:
        plugins = load_plugins_config()
        
        for plugin in plugins:
            if plugin['id'] == plugin_id:
                plugin['enabled'] = not plugin['enabled']
                save_plugins_config(plugins)
                
                return jsonify({
                    "ok": True,
                    "enabled": plugin['enabled']
                })
        
        return jsonify({
            "ok": False,
            "error": "Plugin not found"
        }), 404
        
    except Exception as e:
        print(f"Error toggling plugin: {e}")
        return jsonify({
            "ok": False,
            "error": str(e)
        }), 500

@app.route("/api/plugins/<plugin_id>", methods=["DELETE"])
def api_plugins_delete(plugin_id):
    """Delete a plugin"""
    try:
        plugins = load_plugins_config()
        
        # Find and remove plugin from config
        plugins = [p for p in plugins if p['id'] != plugin_id]
        save_plugins_config(plugins)
        
        # Delete plugin directory
        plugin_dir = Path(f"plugins/{plugin_id}")
        if plugin_dir.exists():
            shutil.rmtree(plugin_dir)
        
        print(f"✅ Deleted plugin: {plugin_id}")
        
        return jsonify({
            "ok": True
        })
        
    except Exception as e:
        print(f"Error deleting plugin: {e}")
        return jsonify({
            "ok": False,
            "error": str(e)
        }), 500

@app.route("/plugins/<plugin_id>/static/<path:filename>")
def serve_plugin_static(plugin_id, filename):
    """Serve plugin static files"""
    try:
        plugin_dir = Path(f"plugins/{plugin_id}/static")
        return send_from_directory(plugin_dir, filename)
    except Exception as e:
        return jsonify({
            "ok": False,
            "error": str(e)
        }), 404
        
        # Register plugin blueprints
try:
    from plugins.biuro_darbuotojai.routes import biuro_darbuotojai_bp
    app.register_blueprint(biuro_darbuotojai_bp)
    print("✅ Registered blueprint: biuro_darbuotojai")
except Exception as e:
    print(f"⚠️ Could not register biuro_darbuotojai blueprint: {e}")
    
# Install pywin32 if not already installed
# Run in terminal: pip install pywin32

# Register AutoMicrosip plugin blueprint
try:
    from plugins.microsip.routes import microsip_bp
    app.register_blueprint(microsip_bp)
    print("✅ Registered blueprint: microsip (Auto-monitoring MicroSIP)")
except Exception as e:
    print(f"⚠️ Could not register microsip blueprint: {e}")
    
@app.route("/api/remote-command", methods=["POST"])
def api_remote_command():
    """Execute remote command via PsExec"""
    try:
        data = request.get_json()
        hostname = data.get("hostname", "").strip()
        ip = data.get("ip", "").strip()
        command = data.get("command", "").strip()
        
        if not hostname or not ip or not command:
            return jsonify({
                "ok": False,
                "error": "Hostname, IP ir komanda privalomi"
            }), 400
        
        psexec_path = r"C:\psexec\psexec.exe"
        if not Path(psexec_path).exists():
            return jsonify({
                "ok": False,
                "error": "PsExec nerastas"
            }), 404
        
        print(f"🔧 Executing command on {hostname} ({ip}): {command}")
        
        # Build PsExec command
        cmd = [
            psexec_path,
            "-accepteula",
            f"\\\\{ip}",
            "cmd",
            "/c",
            command
        ]
        
        try:
            # Execute with timeout
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=30,
                creationflags=subprocess.CREATE_NO_WINDOW if hasattr(subprocess, 'CREATE_NO_WINDOW') else 0
            )
            
            output = proc.stdout
            error = proc.stderr
            
            print(f"    Exit code: {proc.returncode}")
            print(f"    Output: {output[:200] if output else 'None'}...")
            
            if proc.returncode == 0 or output:
                return jsonify({
                    "ok": True,
                    "output": output or "Komanda įvykdyta sėkmingai",
                    "exit_code": proc.returncode
                })
            else:
                return jsonify({
                    "ok": False,
                    "error": error or f"Komanda grąžino klaidos kodą: {proc.returncode}"
                }), 500
                
        except subprocess.TimeoutExpired:
            print(f"    ⏱️ Timeout executing command")
            return jsonify({
                "ok": False,
                "error": "Komandos vykdymas užtruko per ilgai (>30s)"
            }), 500
            
        except Exception as e:
            print(f"    ❌ Error: {e}")
            return jsonify({
                "ok": False,
                "error": str(e)
            }), 500
            
    except Exception as e:
        print(f"💥 Remote command error: {e}")
        import traceback
        traceback.print_exc()
        return jsonify({
            "ok": False,
            "error": str(e)
        }), 500

@app.route("/api/analyze-computer", methods=["POST"])
def api_analyze_computer():
    """Analyze computer with Gemini AI"""
    try:
        data = request.get_json()
        
        # Build prompt from computer data
        hostname = data.get('hostname', '')
        cpu = data.get('cpu', '')
        os_name = data.get('os', '')
        memory = data.get('memory', 'N/A')
        disk_c = data.get('disk_c', {})
        display_primary = data.get('display_primary', '')
        display_secondary = data.get('display_secondary', '')
        softemia = data.get('softemia', {})
        gosign = data.get('gosign', {})
        eset = data.get('eset', 'Neįdiegta')
        raso_web = data.get('raso_web', None)
        raso_tm = data.get('raso_tm', None)
        
        # Determine if it's KASA computer
        is_kasa = 'KASA' in hostname.upper()
        
        # Build info text
        info_lines = [
            f"Kompiuterio pavadinimas: {hostname}",
            f"CPU: {cpu}",
            f"OS: {os_name}",
            f"SOFTEMIA: {'Veikia' if softemia.get('running') else 'Neveikia'} ({softemia.get('version', 'Nežinoma versija')})" if softemia.get('version') else f"SOFTEMIA: {'Įdiegta' if softemia.get('installed') else 'Neįdiegta'}",
            f"GOSIGN: {'Veikia' if gosign.get('running') else 'Neveikia'} ({gosign.get('version', 'Nežinoma versija')})" if gosign.get('version') else f"GOSIGN: {'Įdiegtas' if gosign.get('installed') else 'Neįdiegtas'}",
            f"RASO WEB: {'Veikia' if raso_web else 'Neveikia'}",
            f"RASO TM: {'Veikia' if raso_tm else 'Neveikia'}",
        ]
        
        # Add disk info
        if disk_c:
            info_lines.append(f"C: {disk_c.get('free_gb', 0):.1f} GiB laisva iš {disk_c.get('total_gb', 0):.1f} GiB ({disk_c.get('percent_used', 0):.1f}% užimta)")
        
        # Add displays
        info_lines.append(f"Pirmas ekranas: {display_primary}")
        if display_secondary:
            info_lines.append(f"Antras ekranas: {display_secondary}")
        elif is_kasa:
            info_lines.append("Antras ekranas: Nėra")
        
        # Add ESET
        info_lines.append(f"ESET: {eset}")
        
        prompt = """Tu esi IT technikas, atsakingas tik už kompiuterio ir kasos sistemos sveikatą. Kai pateikiu kompiuterio informaciją, tu:
1. Patikrink:
   * Ar įdiegtas ESET. Jei ne, parašyk: „ESET neįdiegtas – galimi saugumo ir spausdinimo trikdžiai."
   * Ar įdiegtas GoSign. Jei ne, parašyk: „GoSign neįdiegtas – el. parašas neveiks."
   * Ar veikia Softemia. Jei neveikia, parašyk: „Softemia neveikia – el. parašas neveiks."
   * Ar veikia Raso WEB ir Raso TM. Jei neveikia, parašyk: „Raso WEB/TM neveikia – kasos modulis neveiks."
   * Softemia versiją. Jei < 1.5.5.5, parašyk: „Softemia pasenusi (versija X.X.X.X) – rekomenduojamas atnaujinimas į bent 1.5.5.5."
   * CPU – jei labai senas (Pentium, Celeron, senas i3/i5), pridėk: „Gali pasireikšti stiprūs sulėtėjimai – rekomenduojamas kompiuterio atnaujinimas."
   * C:\\ disko vietą – jei likę <10%, parašyk: „Mažai vietos diske – galimas kompiuterio sulėtėjimas, gali trikdyti kasos darbą."
   * Jei tai KASA kompiuteris ir matomas tik vienas ekranas, parašyk: „Neveikia vienas ekranas – galimai nėra rodomos reklamos klientams."
2. Jei viskas veikia tinkamai ir nėra jokių problemų, parašyk TIKSLIAI: „OK"
3. Išvadas rašyk trumpai, atskirose eilutėse, sutelkiant dėmesį tik į problemas.
4. NIEKADA nerašyk „Išvada:", „Apibendrinimas:" ar panašių žodžių.
5. NIEKADA nekartok informacijos – jei parašei apie problemą, nerašyk jos dar kartą.
6. Ignoruok visus kitus neesminius duomenis (gamintojus, adresus, telefonus ir t.t.), išskyrus tuos, kurie turi įtakos programinei įrangai, diskui, CPU arba ekranams.

Kompiuterio informacija:
""" + "\n".join(info_lines)
        
        # Call Gemini AI
        model = genai.GenerativeModel("models/gemini-2.0-flash-exp")
        response = model.generate_content(prompt)
        
        ai_analysis = response.text.strip()
        
        return jsonify({
            "ok": True,
            "analysis": ai_analysis
        })
        
    except Exception as e:
        print(f"💥 AI analysis error: {e}")
        import traceback
        traceback.print_exc()
        return jsonify({
            "ok": False,
            "error": str(e)
        }), 500

if __name__ == "__main__":
    print("=" * 60)
    print("🚀 Starting IT Dashboard on http://127.0.0.1:5000")
    print(f"📦 Pharmacy cache: {len(pharmacy_cache)} entries loaded")
    print("🔄 Auto-refresh: Every 30 minutes")
    print("=" * 60)
    app.run(host="127.0.0.1", port=5000, debug=False, threaded=True)