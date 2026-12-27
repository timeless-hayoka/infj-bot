# DriftNPCClient.gd — Drop-in Godot 4 client for PHI // DRIFT (drift_npc_adapter.py)
#
# Quick setup:
#   1. Start the adapter locally:
#        python3 drift_npc_adapter.py serve --db-path ./slot1.db --port 8765 --no-llm
#   2. Attach this script to a Node in your scene (or register it as an Autoload).
#   3. Connect to `response_received` / `request_failed` and call `remember()`, `tick()`, `ask_npc()`.
#      Calls made in the same frame are automatically queued in FIFO order.
#
# Example:
#   $DriftNPCClient.remember("merchant_mara", "bridge_promise", "Broke promise and sold the key", -0.6, 0.4)
#   $DriftNPCClient.tick("merchant_mara", 4.0)
#   $DriftNPCClient.ask_npc("merchant_mara", "Still friends?")

extends Node
class_name DriftNPCClient

@export var base_url: String = "http://127.0.0.1:8765"

signal response_received(endpoint: String, data: Dictionary)
signal request_failed(endpoint: String, status_code: int, message: String)

var _http: HTTPRequest
var _queue: Array[Dictionary] = []
var _in_flight: bool = false
var _pending_endpoint: String = ""


func _ready() -> void:
	_http = HTTPRequest.new()
	add_child(_http)
	_http.request_completed.connect(_on_request_completed)


func remember(
	npc_id: String,
	fact_key: String,
	fact_value: String,
	trust_delta: float = 0.0,
	stress_delta: float = 0.0,
	fatigue_delta: float = 0.0,
	source_event: String = "godot_event"
) -> void:
	_enqueue("POST", "/remember", {
		"npc_id": npc_id,
		"fact_key": fact_key,
		"fact_value": fact_value,
		"trust_delta": trust_delta,
		"stress_delta": stress_delta,
		"fatigue_delta": fatigue_delta,
		"source_event": source_event,
	})


func tick(npc_id: String, hours: float) -> void:
	_enqueue("POST", "/tick", {
		"npc_id": npc_id,
		"hours": hours,
	})


func get_context(npc_id: String, player_message: String = "") -> void:
	_enqueue("POST", "/context", {
		"npc_id": npc_id,
		"player_message": player_message,
	})


func ask_npc(npc_id: String, player_message: String) -> void:
	_enqueue("POST", "/respond", {
		"npc_id": npc_id,
		"player_message": player_message,
	})


func get_state(npc_id: String) -> void:
	_enqueue("GET", "/state/" + npc_id.uri_encode(), {})


func get_history(npc_id: String, fact_key: String) -> void:
	_enqueue("GET", "/history/" + npc_id.uri_encode() + "/" + fact_key.uri_encode(), {})


func _enqueue(method: String, endpoint: String, payload: Dictionary) -> void:
	_queue.append({"method": method, "endpoint": endpoint, "payload": payload})
	_pump_queue()


func _pump_queue() -> void:
	if _in_flight or _queue.is_empty():
		return
	var job: Dictionary = _queue.pop_front()
	_in_flight = true
	_pending_endpoint = String(job["endpoint"])
	var url := base_url.rstrip("/") + _pending_endpoint
	var err: int
	if job["method"] == "GET":
		err = _http.request(url)
	else:
		var headers := PackedStringArray(["Content-Type: application/json"])
		var body := JSON.stringify(job["payload"])
		err = _http.request(url, headers, HTTPClient.METHOD_POST, body)
	if err != OK:
		_in_flight = false
		request_failed.emit(_pending_endpoint, -1, "HTTPRequest failed to start (code %d)" % err)
		_pump_queue()


func _on_request_completed(
	result: int,
	response_code: int,
	_headers: PackedStringArray,
	body: PackedByteArray
) -> void:
	var endpoint := _pending_endpoint
	_in_flight = false
	if result != HTTPRequest.RESULT_SUCCESS:
		request_failed.emit(endpoint, response_code, "Transport error (result %d)" % result)
		_pump_queue()
		return

	var text := body.get_string_from_utf8()
	var parsed = JSON.parse_string(text)
	if typeof(parsed) != TYPE_DICTIONARY:
		request_failed.emit(endpoint, response_code, "Invalid JSON response")
		_pump_queue()
		return

	if response_code >= 200 and response_code < 300 and parsed.get("ok", false):
		response_received.emit(endpoint, parsed)
	else:
		request_failed.emit(endpoint, response_code, str(parsed.get("error", "Unknown error")))
	_pump_queue()
