"""
missionwatch_api.py -- Flask layer over scripts/missionwatch_engine.py.

Read-only monitoring data (no state mutation, no external command
invocation), so this doesn't need @login_required_json -- same precedent
as mef_api.py's own preset/build GET routes.

Routes:
  GET  /missionwatch                            Page
  GET  /api/missionwatch/clusters               List configured clusters (reuses mef_clusters)
  GET  /api/missionwatch/evaluate/<key>         Evaluate one preset cluster's sites now
  POST /api/missionwatch/mission                Save (upsert by mission_id) + evaluate an ad hoc MISSION
  GET  /api/missionwatch/mission/<mission_id>   Reload a previously-saved ad hoc mission by its CAP mission number
"""
from flask import Blueprint, jsonify, render_template, request

from scripts import mef_clusters
from scripts import missionwatch_engine

missionwatch_api = Blueprint('missionwatch_api', __name__)


@missionwatch_api.route('/missionwatch')
def missionwatch_page():
    return render_template('missionwatch.html',
                            clusters=mef_clusters.preset_list(),
                            manual_review_rules=missionwatch_engine.MANUAL_REVIEW_RULES)


@missionwatch_api.route('/api/missionwatch/clusters', methods=['GET'])
def api_clusters():
    return jsonify({'clusters': [
        {'key': k, 'label': label, 'mission_type': mtype}
        for k, label, mtype in mef_clusters.preset_list()
    ]})


@missionwatch_api.route('/api/missionwatch/evaluate/<key>', methods=['GET'])
def api_evaluate(key):
    try:
        result = missionwatch_engine.evaluate_cluster(key)
        return jsonify(result)
    except ValueError as e:
        return jsonify({'error': str(e)}), 400
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@missionwatch_api.route('/api/missionwatch/mission', methods=['POST'])
def api_mission():
    body = request.get_json(silent=True) or {}
    raw_sats = body.get('satellites', [])
    satellites = raw_sats if isinstance(raw_sats, list) else str(raw_sats).split(',')
    try:
        result = missionwatch_engine.evaluate_adhoc(
            body.get('primary'), satellites,
            mission_name=body.get('mission_name'), mission_id=body.get('mission_id'),
            criteria=body.get('criteria'))
        return jsonify(result)
    except ValueError as e:
        return jsonify({'error': str(e)}), 400
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@missionwatch_api.route('/api/missionwatch/mission/<mission_id>', methods=['GET'])
def api_mission_reload(mission_id):
    try:
        result = missionwatch_engine.evaluate_saved_mission(mission_id)
        return jsonify(result)
    except ValueError as e:
        return jsonify({'error': str(e)}), 400
    except Exception as e:
        return jsonify({'error': str(e)}), 500
