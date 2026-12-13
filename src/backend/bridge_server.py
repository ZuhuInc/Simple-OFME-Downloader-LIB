"""
Fanta OFME Downloader - HTTP & WebSocket Bridge Server
Modular server using decoupled controllers for games, downloads, steam, version checks, and settings.
"""

import os
import secrets
import sys
import logging
from flask import Flask, jsonify, request
from flask_socketio import SocketIO

# Suppress Werkzeug development server startup banner
logging.getLogger('werkzeug').setLevel(logging.ERROR)

# Ensure backend package can be imported
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from backend.config import Config
from backend.database import DatabaseManager
from backend.downloader import Downloader
from backend.extractor import Extractor
from backend.version_checker import VersionChecker
from backend.steam import SteamManager
from backend.cloud_sync import CloudSyncManager
from backend.achievements import AchievementManager
from backend.security import (
    ALLOWED_SOCKET_ORIGINS,
    ApprovedPathRegistry,
    OAuthNonceStore,
    init_api_token,
    register_security_middleware,
)
from backend.controllers import (
    create_games_blueprint,
    create_downloads_blueprint,
    create_steam_blueprint,
    create_version_checker_blueprint,
    create_settings_blueprint,
    create_cloud_blueprint,
    create_achievements_blueprint
)

app = Flask(__name__)
app.config['SECRET_KEY'] = secrets.token_hex(32)

socketio = SocketIO(app, cors_allowed_origins=ALLOWED_SOCKET_ORIGINS, async_mode='threading')

api_token = init_api_token()
approved_paths = ApprovedPathRegistry()
oauth_nonces = OAuthNonceStore()
register_security_middleware(app, socketio, api_token, oauth_nonces)

# Initialize Core Services
config = Config()
cloud_sync = CloudSyncManager(data_folder=config.data_folder, config=config)
db_manager = DatabaseManager(cache_dir=config.cache_folder, default_url=config.get("db_url"), config=config)
extractor = Extractor(winrar_path=config.get("winrar_path"))
downloader = Downloader(
    download_path=config.get("download_path"),
    max_concurrency=int(config.get("concurrent_downloads", 2)),
    config=config,
    extractor=extractor,
    approved_paths=approved_paths
)
version_checker = VersionChecker(
    webhook_url=config.get("webhook_url", ""),
    enable_notifications=config.get("enable_notifications", True)
)
steam_manager = SteamManager(custom_path=config.get("steam_path"))
achievement_manager = AchievementManager(config=config, socketio=socketio)

# Connect downloader and achievements events to WebSocket
def on_download_progress(job_data):
    try:
        socketio.emit("download_progress", job_data)
    except Exception as e:
        print(f"[Bridge] Socket emit error: {e}")

downloader.set_callback(on_download_progress)

def on_achievement_unlocked(ach_data):
    try:
        socketio.emit("achievement_unlocked", ach_data)
    except Exception as e:
        print(f"[Bridge] Socket emit achievement error: {e}")

achievement_manager.set_callback(on_achievement_unlocked)

@app.route('/api/security/approve-path', methods=['POST'])
def approve_native_path():
    data = request.get_json(silent=True) or {}
    raw_path = str(data.get('path') or '').strip()
    kind = str(data.get('kind') or 'dir').strip().lower()
    ok, result = approved_paths.add(raw_path, kind=kind)
    if not ok:
        return jsonify({"success": False, "error": result}), 400
    return jsonify({"success": True, "path": result})

# Register Controller Blueprints
app.register_blueprint(create_games_blueprint(db_manager, config, cloud_sync=cloud_sync, approved_paths=approved_paths))
app.register_blueprint(create_downloads_blueprint(downloader, extractor, config, socketio, approved_paths=approved_paths))
app.register_blueprint(create_steam_blueprint(steam_manager, config, db_manager, approved_paths=approved_paths))
app.register_blueprint(create_version_checker_blueprint(version_checker, db_manager, config, socketio))
app.register_blueprint(create_settings_blueprint(config, extractor, steam_manager, db_manager, downloader, version_checker))
app.register_blueprint(create_cloud_blueprint(cloud_sync, config, db_manager, oauth_nonces=oauth_nonces))
app.register_blueprint(create_achievements_blueprint(achievement_manager, config, db_manager))

# Initial database pre-fetch on startup
try:
    db_manager.fetch_and_load(installed_data=config.data)
except Exception as e:
    print(f"[Bridge] Initial DB fetch skipped: {e}")


if __name__ == '__main__':
    port = int(os.environ.get('FANTA_BACKEND_PORT', '5004'))
    print(f"[Bridge] Starting Fanta OFME Backend Bridge on 127.0.0.1:{port}")
    socketio.run(app, host='127.0.0.1', port=port, debug=False, log_output=False, allow_unsafe_werkzeug=True)
