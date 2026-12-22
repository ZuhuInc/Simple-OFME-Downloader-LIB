"""
Steam Controller Blueprint
Handles Steam library detection, user accounts, active account selection,
reading/adding/deleting non-Steam shortcuts, and cloud save sync paths.
"""

from flask import Blueprint, jsonify, request
from ..security import validate_game_exe


def create_steam_blueprint(steam_manager, config, db_manager=None, approved_paths=None):
    bp = Blueprint('steam', __name__, url_prefix='/api/steam')

    def _get_db_games():
        if db_manager and hasattr(db_manager, 'games'):
            return db_manager.games
        return None

    @bp.route('/accounts', methods=['GET'])
    def get_steam_accounts():
        accounts = steam_manager.get_user_accounts()
        configured_id = config.get("steam_id") or config.get("steam_user_id") or ""
        active_id = steam_manager.get_active_account_id(configured_id)

        # Find active account details
        active_acc = None
        for a in accounts:
            if a.get("account_id") == active_id:
                active_acc = a
                break

        if not active_acc and accounts:
            active_acc = accounts[0]
            active_id = active_acc.get("account_id")

        return jsonify({
            "success": True,
            "steam_path": steam_manager.steam_path,
            "accounts": accounts,
            "active_user": active_id,
            "active_account": active_acc
        })

    @bp.route('/select-account', methods=['POST'])
    def select_steam_account():
        data = request.get_json() or {}
        account_id = str(data.get("account_id", "")).strip()
        if not account_id:
            return jsonify({"error": "Missing account_id"}), 400

        config.set("steam_id", account_id)
        config.set("steam_user_id", account_id)

        accounts = steam_manager.get_user_accounts()
        active_acc = next((a for a in accounts if a["account_id"] == account_id), None)

        fanta_data = getattr(config, 'data', {})
        shortcuts = steam_manager.get_shortcuts(account_id, fanta_games=fanta_data, db_games=_get_db_games())

        return jsonify({
            "success": True,
            "active_user": account_id,
            "active_account": active_acc,
            "shortcuts_count": len(shortcuts)
        })

    @bp.route('/avatar', methods=['GET'])
    def get_steam_avatar():
        steamid64 = request.args.get('steamid64', '').strip()
        if not steamid64:
            return jsonify({"error": "Missing steamid64"}), 400
        avatar_url = steam_manager.get_account_avatar(steamid64)
        return jsonify({
            "success": True,
            "steamid64": steamid64,
            "avatar_url": avatar_url
        })

    @bp.route('/shortcuts', methods=['GET'])
    def get_shortcuts():
        account_id = request.args.get("account_id") or config.get("steam_id") or config.get("steam_user_id")
        fanta_data = getattr(config, 'data', {})
        shortcuts = steam_manager.get_shortcuts(account_id, fanta_games=fanta_data, db_games=_get_db_games())
        fanta_count = sum(1 for s in shortcuts if s.get('is_fanta'))
        return jsonify({
            "success": True,
            "account_id": account_id,
            "shortcuts": shortcuts,
            "fanta_count": fanta_count,
            "total": len(shortcuts)
        })

    def _find_config_key(name: str) -> str:
        norm_name = name.strip().lower()
        for k in getattr(config, 'data', {}).keys():
            if str(k).strip().lower() == norm_name:
                return k
        return name.upper()

    @bp.route('/shortcuts/add', methods=['POST'])
    @bp.route('/add-shortcut', methods=['POST'])
    def add_steam_shortcut():
        data = request.get_json() or {}
        name = data.get('name') or data.get('title')
        exe_path = data.get('exe_path') or data.get('exe')
        start_dir = data.get('start_dir', '')
        icon_path = data.get('icon_path') or data.get('icon', '')
        launch_options = data.get('launch_options', '')
        tags = data.get('tags', ['Online-Fix'])
        account_id = data.get('account_id') or config.get('steam_id') or config.get('steam_user_id')
        auto_artwork = data.get('auto_artwork', True)
        steam_appid = data.get('steam_appid')
        runner_id = str(data.get('runner_id') or '').strip()

        if not name or not exe_path:
            return jsonify({"error": "Missing name or exe_path"}), 400

        matched_location = ""
        for k, v in getattr(config, 'data', {}).items():
            if str(k).strip().lower() == str(name).strip().lower() and isinstance(v, dict):
                matched_location = v.get("location") or ""
                break

        ok_exe, exe_res = validate_game_exe(str(exe_path), matched_location, config, approved_paths)
        if not ok_exe:
            return jsonify({"success": False, "error": exe_res}), 400
        exe_path = exe_res

        # Resolve steam_appid from config or DB if not supplied in request
        if not steam_appid:
            for k, v in getattr(config, 'data', {}).items():
                if k.strip().lower() == name.strip().lower() and isinstance(v, dict):
                    if v.get("steam_appid"):
                        steam_appid = str(v.get("steam_appid"))
                        break
            if not steam_appid:
                for g in (_get_db_games() or []):
                    g_title = g.get("title", "") if hasattr(g, "get") else getattr(g, "title", "")
                    g_appid = g.get("steam_appid") if hasattr(g, "get") else getattr(g, "steam_appid", None)
                    if str(g_title).strip().lower() == name.strip().lower() and g_appid:
                        steam_appid = str(g_appid)
                        break

        res = steam_manager.add_non_steam_game(
            name=name,
            exe_path=exe_path,
            start_dir=start_dir,
            icon_path=icon_path,
            launch_options=launch_options,
            tags=tags,
            account_id=account_id,
            auto_artwork=auto_artwork,
            steam_appid=steam_appid
        )

        # If matching game exists in Data.json, update steam_url, exe_path, runner_exes, and steam_appid
        if res.get("success") and config and hasattr(config, "data"):
            key = _find_config_key(name)
            record = config.data.get(key, {})
            if not isinstance(record, dict):
                record = {}
            record["steam_url"] = res.get("steam_url")
            record["exe_path"] = exe_path
            if runner_id:
                runner_exes = record.get("runner_exes") if isinstance(record.get("runner_exes"), dict) else {}
                runner_exes[runner_id] = exe_path
                record["runner_exes"] = runner_exes
                runner_steam = record.get("runner_steam_urls") if isinstance(record.get("runner_steam_urls"), dict) else {}
                runner_steam[runner_id] = res.get("steam_url")
                record["runner_steam_urls"] = runner_steam
                record["preferred_runner"] = runner_id
            if steam_appid:
                record["steam_appid"] = str(steam_appid)
            config.data[key] = record
            config.save()
            if db_manager and hasattr(db_manager, "update_installed_states"):
                db_manager.update_installed_states(config.data)

        return jsonify(res)

    @bp.route('/shortcuts/artwork', methods=['POST'])
    def customize_steam_artwork():
        data = request.get_json() or {}
        name = data.get('name') or data.get('title')
        exe_path = data.get('exe_path') or data.get('exe', '')
        steam_appid = data.get('steam_appid') or data.get('appid')
        account_id = data.get('account_id') or config.get('steam_id') or config.get('steam_user_id')

        if not name:
            return jsonify({"error": "Missing game name"}), 400

        # Resolve steam_appid from config or DB if not supplied in request
        if not steam_appid:
            for k, v in getattr(config, 'data', {}).items():
                if k.strip().lower() == name.strip().lower() and isinstance(v, dict):
                    if v.get("steam_appid"):
                        steam_appid = str(v.get("steam_appid"))
                        break
            if not steam_appid:
                for g in (_get_db_games() or []):
                    g_title = g.get("title", "") if hasattr(g, "get") else getattr(g, "title", "")
                    g_appid = g.get("steam_appid") if hasattr(g, "get") else getattr(g, "steam_appid", None)
                    if str(g_title).strip().lower() == name.strip().lower() and g_appid:
                        steam_appid = str(g_appid)
                        break

        res = steam_manager.sync_game_artwork(
            name=name,
            exe_path=exe_path,
            steam_appid=steam_appid,
            account_id=account_id
        )

        # If matching game in Data.json and steam_appid provided, update Data.json
        if res.get("success") and steam_appid and config and hasattr(config, "data"):
            key = _find_config_key(name)
            if key in config.data:
                config.data[key]["steam_appid"] = str(steam_appid)
                config.save()

        return jsonify(res)

    @bp.route('/shortcuts/delete', methods=['POST'])
    def delete_steam_shortcut():
        data = request.get_json() or {}
        identifier = data.get('appid') or data.get('name') or data.get('shortcut_id') or data.get('id')
        account_id = data.get('account_id') or config.get('steam_id') or config.get('steam_user_id')

        if identifier is None:
            return jsonify({"error": "Missing appid or shortcut name"}), 400

        res = steam_manager.delete_shortcut(str(identifier), account_id=account_id)

        # If matching game in Data.json had this steam link, clear it
        name = data.get('name')
        if res.get("success") and name and config and hasattr(config, "data"):
            key = name.upper()
            if key in config.data:
                config.data[key]["steam_url"] = None
                config.save()

        return jsonify(res)

    @bp.route('/rescan', methods=['POST'])
    def rescan_steam():
        steam_manager.steam_path = steam_manager.detect_steam_path()
        steam_manager.libraries = steam_manager.detect_libraries()
        accounts = steam_manager.get_user_accounts()
        configured_id = config.get("steam_id") or config.get("steam_user_id") or ""
        active_id = steam_manager.get_active_account_id(configured_id)
        fanta_data = getattr(config, 'data', {})
        shortcuts = steam_manager.get_shortcuts(active_id, fanta_games=fanta_data, db_games=_get_db_games())

        return jsonify({
            "success": True,
            "steam_path": steam_manager.steam_path,
            "libraries": steam_manager.libraries,
            "accounts": accounts,
            "active_user": active_id,
            "shortcuts": shortcuts,
            "fanta_count": sum(1 for s in shortcuts if s.get('is_fanta')),
            "total_shortcuts": len(shortcuts)
        })

    @bp.route('/restart', methods=['POST'])
    def restart_steam():
        res = steam_manager.restart_steam()
        return jsonify(res)

    @bp.route('/libraries', methods=['GET'])
    def get_steam_libraries():
        return jsonify({
            "steam_path": steam_manager.steam_path,
            "libraries": steam_manager.libraries,
            "games": steam_manager.get_installed_games()
        })

    return bp
