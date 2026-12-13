"""
Games Controller Blueprint
Handles game database retrieval, searching, filtering, and manual status overrides.
Includes critical safety protections for game removals and folder operations.
"""

import os
import re
import shutil
import subprocess
import sys
import webbrowser
from flask import Blueprint, jsonify, request
from ..runners_manager import RunnersManager
from ..security import (
    validate_game_exe,
    validate_game_location,
    validate_steam_rungame_url,
)


def create_games_blueprint(db_manager, config, cloud_sync=None, approved_paths=None):
    bp = Blueprint('games', __name__, url_prefix='/api/games')

    @bp.route('', methods=['GET'])
    def get_games():
        query = request.args.get('q', '')
        host = request.args.get('host', '')
        status_filter = request.args.get('status', 'all')
        sort_by = request.args.get('sort', 'default')
        sort_order = request.args.get('order', 'asc')

        if not db_manager.games:
            db_manager.fetch_and_load(config.get("db_url"), installed_data=config.data)
        else:
            db_manager.update_installed_states(config.data)

        games = db_manager.search_and_filter(
            query=query,
            host=host,
            status_filter=status_filter,
            sort_by=sort_by,
            sort_order=sort_order
        )
        return jsonify({
            "games": games,
            "total": len(games),
            "hosts": db_manager.hosts
        })

    @bp.route('/refresh', methods=['POST'])
    def refresh_games():
        games = db_manager.fetch_and_load(config.get("db_url"), force_refresh=True, installed_data=config.data)
        return jsonify({
            "success": True,
            "total": len(games),
            "hosts": db_manager.hosts
        })

    @bp.route('/mark-status', methods=['POST'])
    def mark_game_status():
        data = request.get_json(silent=True) or {}
        game_id = data.get('id')
        title = data.get('title') or game_id
        if not game_id:
            return jsonify({"error": "Missing game id"}), 400

        validated_location = None
        if 'location' in data and str(data.get('location') or '').strip():
            ok_loc, loc_res = validate_game_location(str(data['location']), config, approved_paths)
            if not ok_loc:
                return jsonify({"success": False, "error": loc_res}), 400
            validated_location = loc_res

        key = title.upper()
        game_state = config.data.get(key, {})
        if 'downloaded' in data:
            game_state['downloaded'] = bool(data['downloaded'])
        if 'installed_version' in data:
            game_state['version'] = data['installed_version']
        if 'location' in data:
            game_state['location'] = validated_location if validated_location is not None else ''

        config.data[key] = game_state
        config.save()
        db_manager.update_installed_states(config.data)
        return jsonify({"success": True, "game_state": game_state})

    @bp.route('/remove', methods=['POST'])
    def remove_game():
        data = request.get_json(silent=True) or {}
        game_id = data.get('id', '')
        title = data.get('title', '')
        delete_folder = data.get('delete_folder', False)

        if not game_id and not title:
            return jsonify({"error": "Missing game id or title"}), 400

        norm_title = re.sub(r'[^a-zA-Z0-9]', '', title.lower())
        norm_id = re.sub(r'[^a-zA-Z0-9]', '', game_id.lower())

        found_key = None
        for k in list(config.data.keys()):
            k_norm = re.sub(r'[^a-zA-Z0-9]', '', k.lower())
            if k.upper() == title.upper() or k_norm in (norm_title, norm_id):
                found_key = k
                break

        game_location = config.data[found_key].get('location', '') if found_key else ""

        # Strict canonical validation before removing config or deleting files
        validated_delete_target = None
        if delete_folder and game_location:
            protected_roots = {
                "", "c:\\", "d:\\", "e:\\",
                os.path.normpath(config.get("default_download_path", r"D:\GAMES2")).lower(),
                os.path.normpath(config.get("extract_path", "")).lower(),
                os.path.normpath(config.get("download_path", "")).lower(),
                r"d:\games2", r"d:\games", r"c:\games"
            }

            norm_loc = os.path.normpath(game_location).lower()
            target_to_delete = None

            if norm_loc in protected_roots:
                # Location was pointing to the root container (e.g. D:\GAMES2); only target the game's subfolder!
                sub_candidate = os.path.join(game_location, title)
                if os.path.exists(sub_candidate) and os.path.isdir(sub_candidate):
                    target_to_delete = sub_candidate
            else:
                target_to_delete = game_location

            if target_to_delete:
                ok_del, del_res = validate_game_location(target_to_delete, config, approved_paths)
                if not ok_del:
                    return jsonify({"success": False, "error": del_res}), 400
                if os.path.normpath(del_res).lower() not in protected_roots:
                    validated_delete_target = del_res

        if found_key:
            del config.data[found_key]
            config.save()

        if validated_delete_target and os.path.exists(validated_delete_target) and os.path.isdir(validated_delete_target):
            try:
                shutil.rmtree(validated_delete_target, ignore_errors=True)
                print(f"[Games] Safely deleted specific game subfolder: {validated_delete_target}")
            except Exception as e:
                print(f"[Games] Error deleting game subfolder: {e}")

        db_manager.update_installed_states(config.data)
        return jsonify({"success": True, "removed": found_key or title})

    @bp.route('/remove-steam', methods=['POST'])
    def remove_steam_link():
        data = request.get_json() or {}
        game_id = data.get('id', '')
        title = data.get('title', '')

        if not game_id and not title:
            return jsonify({"error": "Missing game id or title"}), 400

        norm_title = re.sub(r'[^a-zA-Z0-9]', '', title.lower())
        norm_id = re.sub(r'[^a-zA-Z0-9]', '', game_id.lower())

        found_key = None
        for k in list(config.data.keys()):
            k_norm = re.sub(r'[^a-zA-Z0-9]', '', k.lower())
            if k.upper() == title.upper() or k_norm in (norm_title, norm_id):
                found_key = k
                break

        if found_key and 'steam_url' in config.data[found_key]:
            del config.data[found_key]['steam_url']
            config.save()
            db_manager.update_installed_states(config.data)
            return jsonify({"success": True, "message": "Steam shortcut link removed", "game": found_key})

        return jsonify({"success": True, "message": "No Steam shortcut link was found for this title"})

    @bp.route('/add', methods=['POST'])
    def add_game():
        data = request.get_json(silent=True) or {}
        title = (data.get('title') or data.get('name') or '').strip()
        if not title:
            return jsonify({"success": False, "error": "Game title is required."}), 400

        try:
            entry = db_manager.add_or_update_game(data, installed_data=config.data)
            return jsonify({
                "success": True,
                "message": f"Successfully added '{title}' to Data.json!",
                "game": entry.to_dict()
            })
        except Exception as e:
            print(f"[GamesController] Error adding game: {e}")
            return jsonify({"success": False, "error": str(e)}), 500

    @bp.route('/scrape-info', methods=['POST'])
    def scrape_game_info():
        from ..scraper_service import OnlineFixScraper
        data = request.get_json(silent=True) or {}
        url = (data.get('url') or data.get('origin_url') or '').strip()
        host = data.get('preferred_host') or 'GoFile'

        if not url:
            return jsonify({"success": False, "error": "URL is required for scraping."}), 400

        try:
            scraper = OnlineFixScraper(
                username=config.get("ofme_username", ""),
                password=config.get("ofme_password", "")
            )
            scraped = scraper.scrape_game_page(url, preferred_host=host)
            return jsonify(scraped)
        except Exception as e:
            print(f"[GamesController] Scrape info error: {e}")
            return jsonify({"success": False, "error": str(e)}), 500

    def _find_config_key_and_location(title: str = "", game_id: str = "", matched_game=None):
        resolved_title = (getattr(matched_game, 'title', None) if matched_game else None) or title or ""
        norm_title = re.sub(r'[^a-zA-Z0-9]', '', resolved_title.lower())
        norm_no_the = re.sub(r'^the', '', norm_title)
        norm_id = re.sub(r'[^a-zA-Z0-9]', '', (game_id or "").lower())

        found_key = None
        for k in list(config.data.keys()):
            k_str = str(k)
            k_norm = re.sub(r'[^a-zA-Z0-9]', '', k_str.lower())
            if (resolved_title and k_str.strip().lower() == resolved_title.strip().lower()) or \
               (norm_title and k_norm == norm_title) or \
               (norm_id and k_norm == norm_id):
                found_key = k
                break

        game_state = config.data.get(found_key, {}) if (found_key and isinstance(config.data.get(found_key), dict)) else {}
        raw_loc = (getattr(matched_game, 'location', None) if matched_game else None) or game_state.get('location') or ''
        runners_def = (getattr(matched_game, 'runners', None) if matched_game else None) or []

        def _has_runner_or_game_files(cand_dir: str) -> bool:
            if not cand_dir or not os.path.isdir(cand_dir):
                return False
            for rdef in runners_def:
                folder = rdef.get('folder')
                if folder and os.path.isdir(os.path.join(cand_dir, folder)):
                    return True
            return False

        location = raw_loc if (raw_loc and os.path.isdir(raw_loc)) else ''
        if hasattr(db_manager, '_resolve_valid_location') and resolved_title:
            candidate = db_manager._resolve_valid_location(resolved_title, raw_loc or location, config)
            if candidate and os.path.isdir(candidate):
                location = candidate

        # If location still doesn't exist or doesn't contain runner subfolders, probe GAMES2 / base dirs / title subdirs
        if resolved_title and (not location or (runners_def and not _has_runner_or_game_files(location))):
            bases = [
                location,
                config.get("extract_path"),
                config.get("default_download_path"),
                config.get("download_path"),
                r"D:\Games",
                r"C:\Games",
                r"D:\GAMES2",
            ]
            for base in bases:
                if not base or not os.path.isdir(base):
                    continue
                for check_root in (base, os.path.join(base, "GAMES2")):
                    if not os.path.isdir(check_root):
                        continue
                    try:
                        for entry in os.listdir(check_root):
                            sub = os.path.join(check_root, entry)
                            if not os.path.isdir(sub) or entry.startswith("_"):
                                continue
                            ekey = re.sub(r'[^a-zA-Z0-9]', '', entry.lower())
                            eno_the = re.sub(r'^the', '', ekey)
                            if (norm_title and ekey == norm_title) or (norm_no_the and eno_the == norm_no_the):
                                if not location or not _has_runner_or_game_files(location) or _has_runner_or_game_files(sub):
                                    location = sub
                                    break
                    except Exception:
                        pass
                if location and (not runners_def or _has_runner_or_game_files(location)):
                    break

        if found_key and location and location != raw_loc and os.path.isdir(location):
            config.data[found_key]['location'] = location
            config.save()

        return found_key, location

    @bp.route('/runners', methods=['GET'])
    def get_game_runners():
        game_id = request.args.get('id', '')
        title = request.args.get('title', '')
        if not game_id and not title:
            return jsonify({"error": "Missing game id or title"}), 400

        # Find matching game in db_manager
        matched_game = None
        for g in db_manager.games:
            if (game_id and g.id == game_id) or (title and g.title.lower() == title.lower()):
                matched_game = g
                break

        if not matched_game:
            return jsonify({"error": "Game not found"}), 404

        runners_def = getattr(matched_game, 'runners', []) or []
        found_key, location = _find_config_key_and_location(matched_game.title, matched_game.id, matched_game)
        game_state = config.data.get(found_key, {}) if (found_key and isinstance(config.data.get(found_key), dict)) else {}

        saved_runner_exes = dict(game_state.get('runner_exes') or {}) if isinstance(game_state.get('runner_exes'), dict) else {}
        saved_runner_steam_urls = dict(game_state.get('runner_steam_urls') or {}) if isinstance(game_state.get('runner_steam_urls'), dict) else {}

        statuses = RunnersManager.get_runners_status(
            location,
            runners_def,
            saved_runner_exes=saved_runner_exes,
            saved_runner_steam_urls=saved_runner_steam_urls
        )

        # Persist any newly discovered target_exe into runner_exes so all runner paths stay saved
        if found_key:
            updated_exes = False
            for st in statuses:
                rid = st.get('id')
                texe = st.get('target_exe')
                if rid and texe and os.path.isfile(texe) and saved_runner_exes.get(rid) != texe:
                    if not saved_runner_exes.get(rid) or not os.path.isfile(saved_runner_exes.get(rid)):
                        saved_runner_exes[rid] = texe
                        updated_exes = True
            if updated_exes:
                config.data[found_key]['runner_exes'] = saved_runner_exes
                config.save()

        preferred = game_state.get('preferred_runner', '')

        return jsonify({
            "success": True,
            "game": matched_game.title,
            "location": location,
            "preferred_runner": preferred,
            "runner_exes": saved_runner_exes,
            "runners": statuses
        })

    @bp.route('/runners/select', methods=['POST'])
    def select_game_runner():
        data = request.get_json(silent=True) or {}
        game_id = data.get('id', '')
        title = data.get('title', '')
        runner_id = str(data.get('runner_id') or '').strip()
        exe_path = str(data.get('exe_path') or '').strip()

        if not (game_id or title) or not runner_id:
            return jsonify({"success": False, "error": "Missing game identifier or runner_id"}), 400

        matched_game = None
        for g in db_manager.games:
            if (game_id and g.id == game_id) or (title and g.title.lower() == title.lower()):
                matched_game = g
                break

        found_key, location = _find_config_key_and_location(
            (matched_game.title if matched_game else title),
            game_id,
            matched_game
        )
        if not found_key:
            resolved_name = (matched_game.title if matched_game else title) or game_id
            found_key = resolved_name.upper()
            config.data.setdefault(found_key, {})

        record = config.data.get(found_key)
        if not isinstance(record, dict):
            record = {}

        validated_exe = ""
        if exe_path:
            ok_exe, exe_res = validate_game_exe(exe_path, location or '', config, approved_paths)
            if not ok_exe:
                return jsonify({"success": False, "error": exe_res}), 400
            validated_exe = exe_res

        record['preferred_runner'] = runner_id
        runner_exes = record.get('runner_exes') if isinstance(record.get('runner_exes'), dict) else {}
        if validated_exe:
            runner_exes[runner_id] = validated_exe
            record['exe_path'] = validated_exe
        elif runner_id in runner_exes and os.path.isfile(runner_exes[runner_id]):
            record['exe_path'] = runner_exes[runner_id]
        record['runner_exes'] = runner_exes

        runner_steam = record.get('runner_steam_urls') if isinstance(record.get('runner_steam_urls'), dict) else {}
        if runner_id in runner_steam:
            record['steam_url'] = runner_steam[runner_id]

        config.data[found_key] = record
        config.save()
        db_manager.update_installed_states(config.data)

        return jsonify({
            "success": True,
            "preferred_runner": runner_id,
            "runner_exes": runner_exes,
            "steam_url": record.get('steam_url')
        })

    @bp.route('/runners/install', methods=['POST'])
    def install_game_runner():
        data = request.get_json(silent=True) or {}
        game_id = data.get('id', '')
        title = data.get('title', '')
        runner_id = data.get('runner_id', '')

        if not runner_id:
            return jsonify({"success": False, "error": "Missing runner_id"}), 400

        matched_game = None
        for g in db_manager.games:
            if (game_id and g.id == game_id) or (title and g.title.lower() == title.lower()):
                matched_game = g
                break

        if not matched_game:
            return jsonify({"success": False, "error": "Game not found"}), 404

        runners_def = getattr(matched_game, 'runners', []) or []
        runner_def = next((r for r in runners_def if r.get('id') == runner_id), None)
        if not runner_def:
            return jsonify({"success": False, "error": f"Runner '{runner_id}' not found for game"}), 404

        found_key, detected_location = _find_config_key_and_location(matched_game.title, matched_game.id, matched_game)
        location = detected_location or matched_game.location or ''
        req_location = str(data.get('location') or '').strip()
        if not location and req_location:
            ok_req_loc, req_loc_res = validate_game_location(req_location, config, approved_paths)
            if not ok_req_loc:
                return jsonify({"success": False, "error": req_loc_res}), 400
            location = req_loc_res

        if not location or not os.path.exists(location):
            return jsonify({"success": False, "error": "Game installation folder not found. Please download the game first before installing runners."}), 404

        ok_loc, loc_res = validate_game_location(location, config, approved_paths)
        if not ok_loc:
            return jsonify({"success": False, "error": loc_res}), 400
        location = loc_res

        res = RunnersManager.install_or_update_runner(location, runner_def)
        if res.get("success") and found_key and res.get("primary_exe"):
            rec = config.data.get(found_key)
            if isinstance(rec, dict):
                r_exes = rec.get("runner_exes") if isinstance(rec.get("runner_exes"), dict) else {}
                r_exes[runner_id] = res["primary_exe"]
                rec["runner_exes"] = r_exes
                config.save()
        return jsonify(res)

    def _launch_builder_and_track(builder_exe: str, location: str, runner_def: dict, found_key: str, runner_id: str):
        import threading
        builder_dir = os.path.dirname(builder_exe)
        flags = subprocess.CREATE_NEW_CONSOLE if (sys.platform == 'win32' and hasattr(subprocess, 'CREATE_NEW_CONSOLE')) else 0
        proc = subprocess.Popen(
            [builder_exe],
            cwd=builder_dir,
            creationflags=flags
        )
        print(f"[Games] Runner builder launched: {builder_exe} (PID: {proc.pid})", flush=True)

        def wait_and_mark_built():
            try:
                proc.wait()
                built_exe = RunnersManager.mark_builder_completed(location, runner_def)
                if built_exe and found_key and isinstance(config.data.get(found_key), dict):
                    r_exes = config.data[found_key].get("runner_exes")
                    if not isinstance(r_exes, dict):
                        r_exes = {}
                    r_exes[runner_id] = built_exe
                    config.data[found_key]["runner_exes"] = r_exes
                    config.data[found_key]["exe_path"] = built_exe
                    config.save()
                    if hasattr(db_manager, "update_installed_states"):
                        db_manager.update_installed_states(config.data)
            except Exception as exc:
                print(f"[Games] Builder watcher notice: {exc}", flush=True)

        threading.Thread(target=wait_and_mark_built, daemon=True).start()
        return proc

    @bp.route('/runners/run-builder', methods=['POST'])
    def run_runner_builder():
        data = request.get_json(silent=True) or {}
        game_id = data.get('id', '')
        title = data.get('title', '')
        runner_id = str(data.get('runner_id') or '').strip()

        if not runner_id:
            return jsonify({"success": False, "error": "Missing runner_id"}), 400

        matched_game = None
        for g in db_manager.games:
            if (game_id and g.id == game_id) or (title and g.title.lower() == title.lower()):
                matched_game = g
                break

        if not matched_game:
            return jsonify({"success": False, "error": "Game not found"}), 404

        runners_def = getattr(matched_game, 'runners', []) or []
        runner_def = next((r for r in runners_def if r.get('id') == runner_id), None)
        if not runner_def:
            return jsonify({"success": False, "error": f"Runner '{runner_id}' not found for game"}), 404

        found_key, location = _find_config_key_and_location(matched_game.title, matched_game.id, matched_game)
        if not location or not os.path.isdir(location):
            return jsonify({"success": False, "error": "Game installation folder not found."}), 404

        builder_exe = RunnersManager.find_builder_executable(location, runner_def)
        if not builder_exe or not os.path.isfile(builder_exe):
            return jsonify({"success": False, "error": f"No builder executable found for {runner_def.get('name', runner_id)}."}), 404

        try:
            proc = _launch_builder_and_track(builder_exe, location, runner_def, found_key, runner_id)
            return jsonify({
                "success": True,
                "builder_exe": builder_exe,
                "pid": proc.pid,
                "message": f"Launched {os.path.basename(builder_exe)}! Complete the build step to finish updating {runner_def.get('name', runner_id)}."
            })
        except Exception as e:
            return jsonify({"success": False, "error": f"Failed to launch builder: {e}"}), 500

    @bp.route('/launch', methods=['POST'])
    def launch_game():
        data = request.get_json(silent=True) or {}
        game_id = data.get('id', '')
        title = data.get('title', '')
        direct_only = data.get('direct_only', False)
        runner_id = data.get('runner_id') or data.get('runner')

        norm_title = re.sub(r'[^a-zA-Z0-9]', '', title.lower())
        norm_id = re.sub(r'[^a-zA-Z0-9]', '', game_id.lower())

        found_key = None
        for k in list(config.data.keys()):
            k_norm = re.sub(r'[^a-zA-Z0-9]', '', k.lower())
            if k.upper() == title.upper() or k_norm in (norm_title, norm_id):
                found_key = k
                break

        game_data = config.data.get(found_key, {}) if found_key else {}

        # 1. Check if launched via Steam (server-side state only, never raw request steam_url)
        steam_url = game_data.get('steam_url')
        if steam_url and not direct_only and not runner_id:
            if not validate_steam_rungame_url(str(steam_url)):
                return jsonify({"success": False, "error": "Invalid stored Steam launch URL"}), 400
            try:
                if sys.platform == 'win32' and hasattr(os, 'startfile'):
                    os.startfile(steam_url)
                else:
                    webbrowser.open(steam_url)
                return jsonify({
                    "success": True,
                    "method": "steam",
                    "steam_url": steam_url,
                    "message": f"Launching {title or found_key} on Steam..."
                })
            except Exception as e:
                return jsonify({"success": False, "error": f"Failed to launch on Steam: {e}"}), 500

        # 2. Locate executable and determine launch args
        target_exe = None
        launch_args = []

        # Find matching game in db_manager for runner lookup
        matched_game = None
        for g in db_manager.games:
            if (game_id and g.id == game_id) or (title and g.title.lower() == title.lower()):
                matched_game = g
                break

        game_runners = getattr(matched_game, 'runners', []) if matched_game else []
        chosen_runner = None
        if runner_id:
            chosen_runner = next((r for r in game_runners if r.get('id') == runner_id), None)
        elif not game_data.get('exe_path') and game_runners:
            # Check if there is a preferred runner stored
            pref_id = game_data.get('preferred_runner')
            if pref_id:
                chosen_runner = next((r for r in game_runners if r.get('id') == pref_id), None)
            if not chosen_runner:
                chosen_runner = game_runners[0]

        _, detected_loc = _find_config_key_and_location(title, game_id, matched_game)
        location = detected_loc or game_data.get('location')

        if chosen_runner and location:
            rel_p = chosen_runner.get('rel_path', '')
            saved_runner_exes = game_data.get('runner_exes') if isinstance(game_data.get('runner_exes'), dict) else {}
            runner_statuses = RunnersManager.get_runners_status(location, [chosen_runner], saved_runner_exes=saved_runner_exes, check_remote=False)
            r_st = runner_statuses[0] if runner_statuses else {}

            if r_st.get("needs_build") and r_st.get("builder_exe") and os.path.isfile(r_st["builder_exe"]):
                try:
                    builder_exe = r_st["builder_exe"]
                    proc = _launch_builder_and_track(builder_exe, location, chosen_runner, found_key, chosen_runner.get('id', ''))
                    return jsonify({
                        "success": True,
                        "method": "builder",
                        "builder_launched": True,
                        "exe_path": builder_exe,
                        "pid": proc.pid,
                        "message": f"Launched {os.path.basename(builder_exe)} (required once after update). Finish building, then click Play!"
                    })
                except Exception as b_err:
                    return jsonify({"success": False, "error": f"Failed to launch builder: {b_err}"}), 500

            saved_runner_exe = saved_runner_exes.get(chosen_runner.get('id'), '')
            resolved_runner_exe = RunnersManager.find_runner_executable(location, chosen_runner, saved_exe=saved_runner_exe)
            if resolved_runner_exe:
                target_exe = resolved_runner_exe

            if target_exe:
                # Resolve any launch arguments
                raw_args = chosen_runner.get('args', [])
                for arg in raw_args:
                    if isinstance(arg, str) and not arg.startswith("-") and not os.path.isabs(arg):
                        arg_path = os.path.normpath(os.path.join(location, arg))
                        if not os.path.exists(arg_path):
                            # Try searching inside immediate subfolders (e.g. Legend of Zelda - Ocarina of Time/games/...)
                            try:
                                for sub in os.listdir(location):
                                    sub_p = os.path.join(location, sub, arg)
                                    if os.path.exists(sub_p):
                                        arg_path = os.path.normpath(sub_p)
                                        break
                            except Exception:
                                pass
                        launch_args.append(arg_path)
                    else:
                        launch_args.append(str(arg))

                if found_key:
                    config.data[found_key]['preferred_runner'] = chosen_runner.get('id')
                    r_exes = config.data[found_key].get('runner_exes')
                    if not isinstance(r_exes, dict):
                        r_exes = {}
                    r_exes[chosen_runner.get('id')] = target_exe
                    config.data[found_key]['runner_exes'] = r_exes
                    config.save()
            elif runner_id:
                # Specific runner explicitly requested, but its files are not found
                return jsonify({
                    "success": False,
                    "error": f"Runner '{chosen_runner.get('name', runner_id)}' executable not found ({rel_p}). Please install the runner or run its builder."
                }), 404

        if not target_exe:
            target_exe = game_data.get('exe_path')

        if not target_exe or not os.path.exists(target_exe):
            possible_locations = []
            protected_roots = {"C:", "D:", "E:", "F:", "C:\\GAMES", "D:\\GAMES", "D:\\GAMES2"}
            for p in [config.get("extract_path"), config.get("default_download_path"), config.get("download_path")]:
                if p:
                    protected_roots.add(os.path.normpath(p).rstrip("\\/").upper())

            if location:
                norm_loc = os.path.normpath(location).rstrip("\\/").upper()
                if norm_loc not in protected_roots:
                    possible_locations.append(location)
                if title:
                    possible_locations.append(os.path.join(location, title))

            default_bases = [
                config.get("extract_path"),
                config.get("default_download_path"),
                config.get("download_path"),
                r"D:\GAMES2",
                r"D:\Games",
                r"C:\Games"
            ]
            for base in default_bases:
                if base and title:
                    possible_locations.append(os.path.join(base, title))

            from ..extractor import Extractor
            for loc in possible_locations:
                if loc and os.path.exists(loc):
                    cand_exe = Extractor._find_game_exe(loc, game_title=title)
                    if cand_exe and os.path.exists(cand_exe):
                        target_exe = cand_exe
                        break

        if not target_exe or not os.path.exists(target_exe):
            return jsonify({
                "success": False,
                "error": f"Could not find game executable for '{title}'. Please check the installation folder in settings."
            }), 404

        ok_exe, exe_res = validate_game_exe(target_exe, location or '', config, approved_paths)
        if not ok_exe:
            return jsonify({
                "success": False,
                "error": exe_res
            }), 403
        target_exe = exe_res

        # Cache found exe_path in config.data
        if found_key:
            config.data[found_key]['exe_path'] = target_exe
            config.save()

        # 3. Launch the game executable with its working directory set
        exe_dir = os.path.dirname(target_exe)
        try:
            # Check and restore newer cloud save before launching if auto-sync is enabled
            if cloud_sync and cloud_sync.is_auto_sync_enabled():
                try:
                    cloud_sync.check_and_restore_newer_cloud_save(title)
                except Exception as sync_err:
                    print(f"[CloudSync] Launch check warning: {sync_err}", flush=True)

            flags = 0
            if sys.platform == 'win32':
                flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP

            proc = subprocess.Popen(
                [target_exe] + launch_args,
                cwd=exe_dir,
                creationflags=flags,
                close_fds=True
            )
            print(f"[Games] Executable launched: {target_exe} (PID: {proc.pid}) in {exe_dir}", flush=True)

            # Auto-sync save when game exits if auto-sync is enabled
            if cloud_sync and cloud_sync.is_auto_sync_enabled():
                import threading
                def monitor_and_sync(proc_handle, game_title):
                    try:
                        proc_handle.wait()
                        print(f"[CloudSync] Game '{game_title}' process exited. Auto-backing up save...", flush=True)
                        res = cloud_sync.backup_game(game_title)
                        print(f"[CloudSync] Auto-backup result: {res}", flush=True)
                    except Exception as e:
                        print(f"[CloudSync] Auto-backup on exit error: {e}", flush=True)
                threading.Thread(target=monitor_and_sync, args=(proc, title), daemon=True).start()

            return jsonify({
                "success": True,
                "method": "executable",
                "exe_path": target_exe,
                "pid": proc.pid,
                "message": f"Successfully launched {os.path.basename(target_exe)}!"
            })
        except Exception as proc_err:
            print(f"[Games] Popen failed for {target_exe}, attempting startfile fallback: {proc_err}", flush=True)
            if sys.platform == 'win32' and hasattr(os, 'startfile'):
                try:
                    os.startfile(target_exe)
                    return jsonify({
                        "success": True,
                        "method": "startfile",
                        "exe_path": target_exe,
                        "message": f"Launched {os.path.basename(target_exe)} via Windows!"
                    })
                except Exception as sf_err:
                    return jsonify({"success": False, "error": f"Failed to launch executable: {sf_err}"}), 500
            return jsonify({"success": False, "error": f"Failed to launch executable: {proc_err}"}), 500

    return bp
