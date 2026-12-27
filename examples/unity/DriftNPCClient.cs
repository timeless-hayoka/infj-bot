// DriftNPCClient.cs — Drop-in Unity C# client for PHI // DRIFT (drift_npc_adapter.py)
//
// Quick setup:
//   1. Start the adapter locally:
//        python3 drift_npc_adapter.py serve --db-path ./slot1.db --port 8765 --no-llm
//   2. Attach this MonoBehaviour to a GameObject in your scene.
//   3. Call Remember(), Tick(), GetContext(), AskNpc(), or GetState() with a callback.
//
// Example:
//   driftClient.Remember("merchant_mara", "bridge_promise", "Broke promise and sold the key", -0.6f, 0.4f);
//   driftClient.Tick("merchant_mara", 4f);
//   driftClient.AskNpc("merchant_mara", "Still friends?", (ok, json) => Debug.Log(json));

using System;
using System.Collections;
using System.Text;
using UnityEngine;
using UnityEngine.Networking;

namespace PhiDrift.Gaming
{
    public class DriftNPCClient : MonoBehaviour
    {
        [SerializeField]
        private string baseUrl = "http://127.0.0.1:8765";

        [Serializable]
        private class RememberPayload
        {
            public string npc_id;
            public string fact_key;
            public string fact_value;
            public float trust_delta;
            public float stress_delta;
            public float fatigue_delta;
            public string source_event;
        }

        [Serializable]
        private class TickPayload
        {
            public string npc_id;
            public float hours;
        }

        [Serializable]
        private class MessagePayload
        {
            public string npc_id;
            public string player_message;
        }

        public void Remember(
            string npcId,
            string factKey,
            string factValue,
            float trustDelta = 0f,
            float stressDelta = 0f,
            float fatigueDelta = 0f,
            string sourceEvent = "unity_event",
            Action<bool, string> onComplete = null)
        {
            var payload = new RememberPayload
            {
                npc_id = npcId,
                fact_key = factKey,
                fact_value = factValue,
                trust_delta = trustDelta,
                stress_delta = stressDelta,
                fatigue_delta = fatigueDelta,
                source_event = sourceEvent,
            };
            StartCoroutine(SendJson("/remember", JsonUtility.ToJson(payload), onComplete));
        }

        public void Tick(string npcId, float hours, Action<bool, string> onComplete = null)
        {
            var payload = new TickPayload { npc_id = npcId, hours = hours };
            StartCoroutine(SendJson("/tick", JsonUtility.ToJson(payload), onComplete));
        }

        public void GetContext(string npcId, string playerMessage, Action<bool, string> onComplete)
        {
            var payload = new MessagePayload { npc_id = npcId, player_message = playerMessage ?? "" };
            StartCoroutine(SendJson("/context", JsonUtility.ToJson(payload), onComplete));
        }

        public void AskNpc(string npcId, string playerMessage, Action<bool, string> onComplete)
        {
            var payload = new MessagePayload { npc_id = npcId, player_message = playerMessage };
            StartCoroutine(SendJson("/respond", JsonUtility.ToJson(payload), onComplete));
        }

        public void GetState(string npcId, Action<bool, string> onComplete)
        {
            string encoded = UnityWebRequest.EscapeURL(npcId);
            StartCoroutine(SendGet($"/state/{encoded}", onComplete));
        }

        public void GetHistory(string npcId, string factKey, Action<bool, string> onComplete)
        {
            string encodedNpc = UnityWebRequest.EscapeURL(npcId);
            string encodedKey = UnityWebRequest.EscapeURL(factKey);
            StartCoroutine(SendGet($"/history/{encodedNpc}/{encodedKey}", onComplete));
        }

        private IEnumerator SendGet(string endpoint, Action<bool, string> onComplete)
        {
            string url = baseUrl.TrimEnd('/') + endpoint;
            using (var req = UnityWebRequest.Get(url))
            {
                yield return req.SendWebRequest();
                bool ok = req.result == UnityWebRequest.Result.Success;
                string body = ok ? req.downloadHandler.text : (req.error ?? "Request failed");
                onComplete?.Invoke(ok, body);
            }
        }

        private IEnumerator SendJson(string endpoint, string json, Action<bool, string> onComplete)
        {
            string url = baseUrl.TrimEnd('/') + endpoint;
            byte[] bytes = Encoding.UTF8.GetBytes(json);
            using (var req = new UnityWebRequest(url, UnityWebRequest.kHttpVerbPOST))
            {
                req.uploadHandler = new UploadHandlerRaw(bytes);
                req.downloadHandler = new DownloadHandlerBuffer();
                req.SetRequestHeader("Content-Type", "application/json");
                yield return req.SendWebRequest();
                bool ok = req.result == UnityWebRequest.Result.Success;
                string body = ok ? req.downloadHandler.text : (req.error ?? "Request failed");
                onComplete?.Invoke(ok, body);
            }
        }
    }
}
