"""
Flask Controller Blueprint for Cloud Saves & Google Drive Sync
Mounted at /api/cloud
"""

import json
import os
import re
from flask import Blueprint, Response, request, jsonify
from markupsafe import escape


def create_cloud_blueprint(cloud_sync, config, db_manager, oauth_nonces=None):
    bp = Blueprint('cloud', __name__, url_prefix='/api/cloud')

    @bp.route('/status', methods=['GET'])
    def get_cloud_status():
        tokens = cloud_sync.settings.get("google_tokens", {})
        email = tokens.get("email") if tokens else None
        connected = cloud_sync.is_gdrive_connected()
        provider = cloud_sync.get_provider()
        local_path = cloud_sync.settings.get("local_cloud_path") or cloud_sync._detect_default_cloud_folder()
        has_creds = cloud_sync.has_gdrive_credentials()
        client_id = (cloud_sync.settings.get("gdrive_client_id") or "").strip()
        self_hosted_url = (cloud_sync.settings.get("self_hosted_url") or "").strip()
        self_hosted_api_key = (cloud_sync.settings.get("self_hosted_api_key") or "").strip()

        return jsonify({
            "provider": provider,
            "auto_sync": cloud_sync.is_auto_sync_enabled(),
            "gdrive_connected": connected,
            "gdrive_email": email,
            "has_credentials": has_creds,
            "gdrive_client_id": client_id,
            "local_cloud_path": local_path,
            "default_local_path": cloud_sync._detect_default_cloud_folder(),
            "self_hosted_url": self_hosted_url,
            "self_hosted_api_key": self_hosted_api_key,
            "self_hosted_configured": cloud_sync.is_self_hosted_configured(),
            "auto_exclude_steam_cloud": bool(cloud_sync.settings.get("auto_exclude_steam_cloud", True)),
            "excluded_games": cloud_sync.settings.get("excluded_games", [])
        })

    @bp.route('/credentials', methods=['POST'])
    def save_credentials():
        data = request.get_json() or {}
        client_id = (data.get("client_id") or "").strip()
        client_secret = (data.get("client_secret") or "").strip()

        # Support raw or parsed credentials.json file content
        json_content = data.get("credentials_json")
        if json_content and isinstance(json_content, dict):
            app_dict = json_content.get("installed") or json_content.get("web") or json_content
            if isinstance(app_dict, dict):
                client_id = (app_dict.get("client_id") or client_id).strip()
                client_secret = (app_dict.get("client_secret") or client_secret).strip()

        if not client_id:
            return jsonify({"success": False, "error": "Client ID is required"}), 400

        cloud_sync.settings["gdrive_client_id"] = client_id
        if client_secret:
            cloud_sync.settings["gdrive_client_secret"] = client_secret
        cloud_sync.save_settings()
        return jsonify({"success": True, "message": "Google Drive API credentials saved successfully!"})

    @bp.route('/configure', methods=['POST'])
    def configure_cloud():
        data = request.get_json() or {}
        if "provider" in data:
            cloud_sync.settings["provider"] = data["provider"]
        if "auto_sync" in data:
            cloud_sync.settings["auto_sync"] = bool(data["auto_sync"])
        if "auto_exclude_steam_cloud" in data:
            cloud_sync.settings["auto_exclude_steam_cloud"] = bool(data["auto_exclude_steam_cloud"])
        if "local_cloud_path" in data and data["local_cloud_path"]:
            cloud_sync.settings["local_cloud_path"] = data["local_cloud_path"]
        if "self_hosted_url" in data:
            cloud_sync.settings["self_hosted_url"] = (data.get("self_hosted_url") or "").strip()
        if "self_hosted_api_key" in data:
            cloud_sync.settings["self_hosted_api_key"] = (data.get("self_hosted_api_key") or "").strip()
        if "gdrive_client_id" in data and data["gdrive_client_id"]:
            cloud_sync.settings["gdrive_client_id"] = data["gdrive_client_id"].strip()
        if "gdrive_client_secret" in data and data["gdrive_client_secret"]:
            cloud_sync.settings["gdrive_client_secret"] = data["gdrive_client_secret"].strip()

        cloud_sync.save_settings()
        return jsonify({"success": True, "settings": cloud_sync.settings})

    @bp.route('/test_self_hosted', methods=['POST'])
    def test_self_hosted():
        data = request.get_json() or {}
        url = data.get("url")
        api_key = data.get("api_key")
        res = cloud_sync.test_self_hosted_connection(url=url, api_key=api_key)
        if res.get("success"):
            if url is not None:
                cloud_sync.settings["self_hosted_url"] = url.strip()
            if api_key is not None:
                cloud_sync.settings["self_hosted_api_key"] = api_key.strip()
            cloud_sync.settings["provider"] = "self_hosted"
            cloud_sync.save_settings()
        return jsonify(res)

    @bp.route('/auth_url', methods=['GET'])
    def get_auth_url():
        needs_setup = not cloud_sync.has_gdrive_credentials()
        # Serve local GIS popup directly on the authorized origin with single-use nonce
        if oauth_nonces is not None:
            nonce = oauth_nonces.issue()
            login_url = f"http://localhost:5004/api/cloud/login?nonce={nonce}"
        else:
            login_url = "http://localhost:5004/api/cloud/login"
        return jsonify({
            "success": True,
            "auth_url": login_url,
            "needs_setup": needs_setup
        })

    @bp.route('/login', methods=['GET'])
    def serve_login_popup():
        nonce = (request.args.get("nonce") or "").strip()
        if oauth_nonces is not None and not oauth_nonces.verify(nonce, consume=False):
            return Response("Forbidden: invalid or expired OAuth session nonce", status=403, mimetype="text/plain")
        cid = (cloud_sync.settings.get("gdrive_client_id") or "63637058417-uqpmtfihh81ddo16rqng9gh5aue612be.apps.googleusercontent.com").strip()
        cid_js = json.dumps(cid)
        nonce_js = json.dumps(nonce)
        html = f"""<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Connect Google Drive - Fanta OFME</title>
    <style>
        body {{
            background: #0e1117;
            color: #e6edf3;
            font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
            display: flex;
            align-items: center;
            justify-content: center;
            height: 100vh;
            margin: 0;
        }}
        .card {{
            background: #161b22;
            border: 1px solid #30363d;
            border-radius: 14px;
            padding: 36px;
            text-align: center;
            max-width: 440px;
            box-shadow: 0 16px 40px rgba(0,0,0,0.5);
        }}
        .icon-box {{
            width: 56px;
            height: 56px;
            border-radius: 14px;
            background: rgba(88, 166, 255, 0.1);
            border: 1px solid rgba(88, 166, 255, 0.25);
            display: flex;
            align-items: center;
            justify-content: center;
            margin: 0 auto 18px;
        }}
        h2 {{ margin: 0 0 8px 0; font-size: 20px; color: #fff; }}
        p {{ color: #8b949e; font-size: 13px; line-height: 1.5; margin: 0 0 24px 0; }}
        .btn {{
            background: #58a6ff;
            color: #fff;
            border: none;
            padding: 12px 24px;
            border-radius: 8px;
            font-weight: 600;
            font-size: 14px;
            cursor: pointer;
            transition: 0.2s;
            display: inline-flex;
            align-items: center;
            gap: 10px;
        }}
        .btn:hover {{ background: #4792ea; }}
        .status {{ margin-top: 16px; font-size: 12px; font-family: monospace; }}
        .success {{ color: #2ea043; }}
        .error {{ color: #f85149; }}
    </style>
    <script src="https://accounts.google.com/gsi/client" async defer></script>
</head>
<body>
    <div class="card">
        <div class="icon-box">
            <svg width="34" height="34" viewBox="0 0 87.3 78" xmlns="http://www.w3.org/2000/svg">
                <path d="m6.6 66.85 3.85 6.65c.8 1.4 1.95 2.5 3.3 3.3l13.75-23.8h-27.5c0 1.55.4 3.1 1.2 4.5z" fill="#0066da"/>
                <path d="m43.65 25-13.75-23.8c-1.35.8-2.5 1.9-3.3 3.3l-25.4 44c-.8 1.4-1.2 2.95-1.2 4.5h27.5z" fill="#00ac47"/>
                <path d="m73.55 76.8c1.35-.8 2.5-1.9 3.3-3.3l1.6-2.75 7.65-13.25c.8-1.4 1.2-2.95 1.2-4.5h-27.502l5.852 11.5z" fill="#ea4335"/>
                <path d="m43.65 25 13.75-23.8c-1.35-.8-2.9-1.2-4.5-1.2h-18.5c-1.6 0-3.15.45-4.5 1.2z" fill="#00832d"/>
                <path d="m59.8 53h-32.3l-13.75 23.8c1.35.8 2.9 1.2 4.5 1.2h50.8c1.6 0 3.15-.45 4.5-1.2z" fill="#2684fc"/>
                <path d="m73.4 26.5-12.7-22c-.8-1.4-1.95-2.5-3.3-3.3l-13.75 23.8 16.15 28h27.45c0-1.55-.4-3.1-1.2-4.5z" fill="#ffba00"/>
            </svg>
        </div>
        <h2>Sign In to Google Drive</h2>
        <p>Authorize Fanta OFME to safely backup and synchronize your game saves to your private Google Drive folder.</p>
        <button id="authBtn" class="btn" onclick="startAuth()">
            <svg width="18" height="18" viewBox="0 0 48 48" style="flex-shrink: 0;">
                <path fill="#EA4335" d="M24 9.5c3.54 0 6.71 1.22 9.21 3.6l6.85-6.85C35.9 2.38 30.47 0 24 0 14.62 0 6.51 5.38 2.56 13.22l7.98 6.19C12.43 13.72 17.74 9.5 24 9.5z"/>
                <path fill="#4285F4" d="M46.98 24.55c0-1.57-.15-3.09-.38-4.55H24v9.02h12.94c-.58 2.96-2.26 5.48-4.78 7.18l7.73 6c4.51-4.18 7.09-10.36 7.09-17.65z"/>
                <path fill="#FBBC05" d="M10.53 28.59c-.48-1.45-.76-2.99-.76-4.59s.27-3.14.76-4.59l-7.98-6.19C.92 16.46 0 20.12 0 24c0 3.88.92 7.54 2.56 10.79l7.97-6.2z"/>
                <path fill="#34A853" d="M24 48c6.48 0 11.93-2.13 15.89-5.81l-7.73-6c-2.15 1.45-4.92 2.3-8.16 2.3-6.26 0-11.57-4.22-13.47-9.91l-7.98 6.19C6.51 42.62 14.62 48 24 48z"/>
                <path fill="none" d="M0 0h48v48H0z"/>
            </svg>
            Sign In with Google
        </button>
        <div id="status" class="status"></div>
    </div>

    <script>
        const CLIENT_ID = {cid_js};
        const OAUTH_NONCE = {nonce_js};
        const SCOPES = "https://www.googleapis.com/auth/drive.file https://www.googleapis.com/auth/userinfo.email";
        let tokenClient = null;

        window.addEventListener('load', () => {{
            initGIS();
        }});

        function initGIS() {{
            if (typeof google === 'undefined' || !google.accounts || !google.accounts.oauth2) {{
                setTimeout(initGIS, 100);
                return;
            }}
            tokenClient = google.accounts.oauth2.initTokenClient({{
                client_id: CLIENT_ID,
                scope: SCOPES,
                callback: async (tokenResponse) => {{
                    if (tokenResponse.error) {{
                        document.getElementById('status').className = 'status error';
                        document.getElementById('status').textContent = 'Error: ' + tokenResponse.error;
                        return;
                    }}
                    document.getElementById('status').className = 'status success';
                    document.getElementById('status').textContent = 'Saving authorization...';

                    try {{
                        const res = await fetch('/api/cloud/save-token', {{
                            method: 'POST',
                            headers: {{
                                'Content-Type': 'application/json',
                                'X-OAuth-Nonce': OAUTH_NONCE
                            }},
                            body: JSON.stringify({{
                                access_token: tokenResponse.access_token,
                                expires_in: tokenResponse.expires_in,
                                nonce: OAUTH_NONCE
                            }})
                        }});
                        const data = await res.json();
                        if (data.success) {{
                            document.querySelector('.card').innerHTML = `
                                <div class="icon-box" style="background: rgba(46,160,67,0.15); border-color: rgba(46,160,67,0.4); color: #2ea043;">✓</div>
                                <h2 style="color: #2ea043;">Connected!</h2>
                                <p>Signed in as <strong>${{data.email}}</strong>.<br>Your saves will sync to <code>Fanta OFME Cloud Saves</code>.</p>
                                <p style="font-size: 12px; color: #6e7681;">You can close this tab and return to the Fanta OFME app.</p>
                            `;
                            setTimeout(() => {{ window.close(); }}, 2500);
                        }} else {{
                            throw new Error(data.error || 'Failed to save token');
                        }}
                    }} catch (err) {{
                        document.getElementById('status').className = 'status error';
                        document.getElementById('status').textContent = 'Error: ' + err.message;
                    }}
                }}
            }});

            // Auto-trigger popup
            startAuth();
        }}

        function startAuth() {{
            if (tokenClient) {{
                tokenClient.requestAccessToken({{ prompt: '' }});
            }}
        }}
    </script>
</body>
</html>"""
        return Response(html, mimetype='text/html')

    @bp.route('/save-token', methods=['POST'])
    def save_direct_token():
        import requests as py_requests
        import time as py_time
        data = request.get_json(silent=True) or {}
        if oauth_nonces is not None:
            nonce = (request.headers.get("X-OAuth-Nonce") or data.get("nonce") or "").strip()
            if not oauth_nonces.consume(nonce):
                return jsonify({"success": False, "error": "Invalid or expired OAuth nonce"}), 403
        access_token = data.get("access_token")
        if not access_token:
            return jsonify({"success": False, "error": "access_token is required"}), 400

        # Query userinfo to get email
        email = "Connected Google Account"
        try:
            u_resp = py_requests.get(
                "https://www.googleapis.com/oauth2/v2/userinfo",
                headers={"Authorization": f"Bearer {access_token}"},
                timeout=10
            )
            if u_resp.status_code == 200:
                email = u_resp.json().get("email", email)
        except Exception as e:
            print(f"[CloudController] Error fetching user info: {e}")

        expires_in = int(data.get("expires_in") or 3600)
        token_data = {
            "access_token": access_token,
            "expires_in": expires_in,
            "created_at": py_time.time(),
            "email": email
        }
        cloud_sync.settings["google_tokens"] = token_data
        cloud_sync.settings["provider"] = "gdrive_api"
        cloud_sync.save_settings()

        # Pre-verify / create folder in Drive
        try:
            cloud_sync._get_or_create_gdrive_folder()
        except Exception as fe:
            print(f"[CloudController] Folder init notice: {fe}")

        return jsonify({
            "success": True,
            "email": email,
            "provider": "gdrive_api"
        })

    @bp.route('/oauth_callback', methods=['GET'])
    def oauth_callback():
        code = request.args.get('code')
        error = request.args.get('error')
        state = (request.args.get('state') or '').strip()

        if oauth_nonces is not None and state:
            if not oauth_nonces.consume(state):
                return Response("Forbidden: invalid OAuth state", status=403, mimetype="text/plain")

        if error:
            safe_error = escape(error)
            html = f"""<!DOCTYPE html>
            <html><head><title>Authorization Denied</title><style>
                body {{ background: #0a0a0d; color: #f0eee9; font-family: sans-serif; display: flex; align-items: center; justify-content: center; height: 100vh; margin: 0; }}
                .card {{ background: #121217; padding: 32px; border-radius: 12px; border: 1px solid #e05252; text-align: center; max-width: 450px; }}
                h2 {{ color: #e05252; margin-top: 0; }}
            </style></head><body><div class="card">
                <h2>Authorization Cancelled</h2>
                <p>Google authentication was cancelled: {safe_error}</p>
                <p>You can close this tab and return to Fanta OFME Downloader.</p>
            </div></body></html>"""
            return Response(html, status=400, mimetype='text/html')

        if not code:
            return Response("Missing authorization code", status=400, mimetype="text/plain")

        res = cloud_sync.exchange_oauth_code(code)
        if res.get("success"):
            safe_email = escape(res.get("email", "Google Account"))
            html = f"""<!DOCTYPE html>
            <html><head><title>Google Drive Connected</title><style>
                body {{ background: #0a0a0d; color: #f0eee9; font-family: sans-serif; display: flex; align-items: center; justify-content: center; height: 100vh; margin: 0; }}
                .card {{ background: #121217; padding: 40px; border-radius: 14px; border: 1px solid #d4a853; text-align: center; max-width: 480px; box-shadow: 0 10px 40px rgba(0,0,0,0.6); }}
                h2 {{ color: #d4a853; margin-top: 0; font-size: 24px; }}
                .badge {{ background: rgba(62, 207, 142, 0.15); color: #3ecf8e; border: 1px solid #3ecf8e; padding: 6px 14px; border-radius: 20px; font-weight: bold; display: inline-block; margin-bottom: 16px; }}
                p {{ color: #a3a098; line-height: 1.6; }}
            </style></head><body><div class="card">
                <div class="badge">✓ Authorization Successful</div>
                <h2>Google Drive Connected!</h2>
                <p>Logged in as <strong>{safe_email}</strong></p>
                <p>Your game saves will now automatically sync to your private <code>Fanta OFME Cloud Saves</code> folder.</p>
                <p style="margin-top: 24px; font-size: 13px; color: #6e6b63;">You can close this browser window and return to Fanta OFME Downloader.</p>
            </div></body></html>"""
            return Response(html, mimetype='text/html')
        else:
            return Response(f"OAuth token exchange failed: {escape(str(res.get('error', '')))}", status=500, mimetype="text/plain")

    @bp.route('/disconnect', methods=['POST'])
    def disconnect():
        cloud_sync.disconnect_gdrive()
        return jsonify({"success": True})

    @bp.route('/games', methods=['GET'])
    def list_games():
        results = []
        installed_games = {}

        if config and hasattr(config, "data"):
            installed_games = config.data

        # Pre-index cloud saves for fast responses
        cloud_index = cloud_sync.list_all_cloud_saves()
        steam_index = cloud_sync.get_official_steam_games_index()

        # Build list of games: only include installed games or games saved on the cloud
        # Strictly deduplicate by normalized alphanumeric key so games like "desktop defender"
        # and its cloud index key "desktopdefender" never result in duplicate cards.
        def norm(s: str) -> str:
            return re.sub(r'[^a-zA-Z0-9]', '', str(s)).lower()

        canonical_names = {}
        for k in installed_games.keys():
            k_clean = str(k).strip()
            if k_clean:
                canonical_names[norm(k_clean)] = k_clean

        thumb_map = {}

        if db_manager and hasattr(db_manager, "games"):
            # Safely iterate db_manager.games whether it is a list or dict
            games_source = db_manager.games.values() if isinstance(db_manager.games, dict) else (db_manager.games or [])
            for g in games_source:
                title = getattr(g, "title", None) or (g.get("title") if isinstance(g, dict) else None)
                if title:
                    thumb = getattr(g, "thumbnail", None) or (g.get("thumbnail") if isinstance(g, dict) else "")
                    if thumb:
                        thumb_map[title.strip().lower()] = thumb
                        thumb_map[norm(title)] = thumb

        # Add games from cloud index that exist in cloud storage (without duplicating installed ones)
        if isinstance(cloud_index, dict):
            for c_key, c_val in cloud_index.items():
                if isinstance(c_val, dict) and c_val.get("exists"):
                    if c_val.get("is_alias"):
                        continue
                    c_title = c_val.get("title") or c_val.get("safe_name") or c_key
                    if c_title and str(c_title).strip():
                        c_norm = norm(c_title)
                        if c_norm not in canonical_names:
                            canonical_names[c_norm] = str(c_title).strip()

        for title in sorted(canonical_names.values(), key=lambda x: x.lower()):
            record = installed_games.get(title.upper()) or installed_games.get(title) or {}
            is_downloaded = record.get("downloaded", False)
            location = record.get("location")
            app_id = record.get("app_id")

            # Get thumbnail in O(1)
            thumbnail = thumb_map.get(title.strip().lower()) or thumb_map.get(norm(title), "")

            # Calculate sync status
            status = cloud_sync.get_game_sync_status(title, game_location=location, app_id=app_id, cloud_index=cloud_index, steam_index=steam_index)
            status["is_installed"] = is_downloaded
            status["game_location"] = location
            status["thumbnail"] = thumbnail

            # Filter: only include games that are installed locally OR exist on the cloud (or local save detected)
            if status.get("is_installed") or status.get("cloud_exists") or status.get("local_exists"):
                results.append(status)

        return jsonify({"success": True, "games": results, "total": len(results)})

    @bp.route('/backup', methods=['POST'])
    def backup_game():
        data = request.get_json() or {}
        title = data.get('title')
        custom_save_path = data.get('save_path')
        if not title:
            return jsonify({"success": False, "error": "Missing game title"}), 400

        res = cloud_sync.backup_game(title, custom_save_path)
        return jsonify(res)

    @bp.route('/restore', methods=['POST'])
    def restore_game():
        data = request.get_json() or {}
        title = data.get('title')
        custom_save_path = data.get('save_path')
        if not title:
            return jsonify({"success": False, "error": "Missing game title"}), 400

        res = cloud_sync.restore_game(title, custom_save_path)
        return jsonify(res)

    @bp.route('/delete', methods=['POST'])
    def delete_cloud_save():
        data = request.get_json() or {}
        title = data.get('title')
        if not title:
            return jsonify({"success": False, "error": "Missing game title"}), 400

        res = cloud_sync.delete_cloud_save(title)
        return jsonify(res)

    @bp.route('/set_save_path', methods=['POST'])
    def set_save_path():
        data = request.get_json() or {}
        title = data.get('title')
        save_path = data.get('save_path')
        if not title:
            return jsonify({"success": False, "error": "Missing game title"}), 400

        cloud_sync.settings.setdefault("custom_save_paths", {})[title] = save_path
        cloud_sync.save_settings()
        return jsonify({"success": True, "save_path": save_path})

    @bp.route('/transfer', methods=['POST'])
    def transfer_saves():
        data = request.get_json() or {}
        source_provider = (data.get('source_provider') or '').strip()
        target_provider = (data.get('target_provider') or '').strip()
        mode = (data.get('mode') or 'newer_or_missing').strip()
        switch_to_target = bool(data.get('switch_to_target', True))

        # Build games_catalog if local_pc is involved
        games_catalog = []
        if source_provider == 'local_pc' or target_provider == 'local_pc':
            installed_games = config.data if (config and hasattr(config, "data")) else {}
            canonical_names = {k.strip().lower(): k.strip() for k in installed_games.keys() if k and str(k).strip()}
            if db_manager and hasattr(db_manager, "games"):
                games_source = db_manager.games.values() if isinstance(db_manager.games, dict) else (db_manager.games or [])
                for g in games_source:
                    title = getattr(g, "title", None) or (g.get("title") if isinstance(g, dict) else None)
                    if title:
                        canonical_names[title.strip().lower()] = title.strip()
            for t in sorted(canonical_names.values(), key=lambda x: x.lower()):
                rec = installed_games.get(t.upper()) or installed_games.get(t) or {}
                games_catalog.append({
                    "title": t,
                    "location": rec.get("location"),
                    "app_id": rec.get("app_id")
                })

        res = cloud_sync.transfer_saves(
            source_provider=source_provider,
            target_provider=target_provider,
            mode=mode,
            switch_to_target=switch_to_target,
            games_catalog=games_catalog
        )
        return jsonify(res)

    @bp.route('/exclude', methods=['POST'])
    def toggle_exclude_game():
        data = request.get_json() or {}
        title = (data.get('title') or '').strip()
        excluded = bool(data.get('excluded', True))
        if not title:
            return jsonify({"success": False, "error": "Missing game title"}), 400
        res = cloud_sync.set_game_exclusion(title, excluded)
        return jsonify(res)

    return bp
