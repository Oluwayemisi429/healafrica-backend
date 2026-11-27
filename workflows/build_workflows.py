"""Generates the three n8n workflow files. Run: python3 build_workflows.py
The files are plain n8n exports. Import them with Workflows > Import from file."""
import json, uuid

def node(name, type_, ver, pos, params, **extra):
    n = {"id": str(uuid.uuid5(uuid.NAMESPACE_DNS, name)), "name": name, "type": type_, "typeVersion": ver, "position": pos, "parameters": params}
    n.update(extra)
    return n

def link(conns, a, b, out=0):
    conns.setdefault(a, {"main": []})
    while len(conns[a]["main"]) <= out:
        conns[a]["main"].append([])
    conns[a]["main"][out].append({"node": b, "type": "main", "index": 0})

KEY_CRED = {"httpHeaderAuth": {"id": "REPLACE", "name": "HealAfrica internal API key"}}   # header name X-Internal-Key
def http(name, pos, method, url, body=None, retry=True):
    p = {"method": method, "url": url, "authentication": "genericCredentialType", "genericAuthType": "httpHeaderAuth", "options": {"timeout": 60000}}
    if body is not None:
        p.update({"sendBody": True, "specifyBody": "json", "jsonBody": body})
    extra = {"credentials": KEY_CRED}
    if retry:
        extra.update({"retryOnFail": True, "maxTries": 3, "waitBetweenTries": 5000})
    return node(name, "n8n-nodes-base.httpRequest", 4.2, pos, p, **extra)

CONFIG = node("Config", "n8n-nodes-base.set", 3.4, [-300, 0], {"assignments": {"assignments": [
    {"id": "1", "name": "api_url", "value": "https://YOUR-API-HOST", "type": "string"},
    {"id": "2", "name": "ops_email", "value": "ops@example.org", "type": "string"},
    {"id": "3", "name": "from_email", "value": "registrations@example.org", "type": "string"}]}, "includeOtherFields": True})

# ---------------- 1. process registration ----------------
VERIFY = r"""// Checks the HMAC signature the HealAfrica API puts on every call. Needs env NODE_FUNCTION_ALLOW_BUILTIN=crypto and HA_SHARED_SECRET.
const crypto = require('crypto');
const item = $input.first().json;
const headers = item.headers || {};
const body = item.body || {};
const ts = headers['x-ha-timestamp'];
const sig = headers['x-ha-signature'] || '';
const raw = JSON.stringify(body);   // the API sends compact JSON of ids and ASCII text, so this is byte for byte the same
const expected = crypto.createHmac('sha256', $env.HA_SHARED_SECRET).update(ts + '.' + raw).digest('hex');
const fresh = Math.abs(Date.now() / 1000 - Number(ts)) < 300;
const same = sig.length === expected.length && crypto.timingSafeEqual(Buffer.from(sig), Buffer.from(expected));
return [{ json: { valid: fresh && same, ...body } }];"""

n, c = [], {}
n += [
    node("Registration received", "n8n-nodes-base.webhook", 2, [-700, 0],
         {"httpMethod": "POST", "path": "ha-process-registration", "authentication": "headerAuth", "responseMode": "onReceived", "options": {}},
         webhookId=str(uuid.uuid5(uuid.NAMESPACE_DNS, "ha-process-registration")), credentials={"httpHeaderAuth": {"id": "REPLACE", "name": "HealAfrica webhook key (X-N8N-Auth)"}}),
    CONFIG,
    node("Verify signature", "n8n-nodes-base.code", 2, [-100, 0], {"jsCode": VERIFY}),
    node("Signature valid?", "n8n-nodes-base.if", 2, [150, 0], {"conditions": {"options": {"caseSensitive": True, "typeValidation": "strict"}, "combinator": "and",
         "conditions": [{"id": "a", "leftValue": "={{ $json.valid }}", "rightValue": True, "operator": {"type": "boolean", "operation": "true", "singleValue": True}}]}}),
    node("Stop: bad signature", "n8n-nodes-base.stopAndError", 1, [400, 220], {"errorMessage": "Rejected call: signature or timestamp invalid"}),
    http("Run AI assessment", [400, -100], "POST", "={{ $('Config').first().json.api_url }}/internal/runs/{{ $json.run_id }}/assess"),
    http("Run matching", [650, -100], "POST", "={{ $('Config').first().json.api_url }}/internal/programmes/{{ $('Verify signature').first().json.programme_id }}/matches/run", body="{}"),
    http("Get notification details", [900, -100], "GET", "={{ $('Config').first().json.api_url }}/internal/runs/{{ $('Verify signature').first().json.run_id }}/notification"),
    node("Send confirmation?", "n8n-nodes-base.if", 2, [1150, -100], {"conditions": {"options": {"caseSensitive": True, "typeValidation": "strict"}, "combinator": "and",
         "conditions": [{"id": "b", "leftValue": "={{ $json.send }}", "rightValue": True, "operator": {"type": "boolean", "operation": "true", "singleValue": True}}]}}),
    node("Send confirmation email", "n8n-nodes-base.emailSend", 2.1, [1400, -200], {
        "fromEmail": "={{ $('Config').first().json.from_email }}", "toEmail": "={{ $json.email }}",
        "subject": "={{ $json.language === 'fr' ? 'Votre inscription a bien été reçue' : 'We received your registration' }}",
        "emailFormat": "text",
        "text": "={{ $json.language === 'fr' ? 'Merci. Votre inscription (' + $json.reference + ') à ' + $json.programme + ' a bien été reçue. Nous vous contacterons.' : 'Thank you. We received your registration (' + $json.reference + ') for ' + $json.programme + '. We will be in touch.' }}",
        "options": {}}, credentials={"smtp": {"id": "REPLACE", "name": "HealAfrica SMTP"}}, onError="continueRegularOutput"),
    http("Tell API the run failed", [650, 200], "POST", "={{ $('Config').first().json.api_url }}/internal/runs/{{ $('Verify signature').first().json.run_id }}/failed",
         body='={{ JSON.stringify({error: ($json.error && $json.error.message) || "workflow step failed"}) }}', retry=False),
]
for a, b, o in [("Registration received", "Config", 0), ("Config", "Verify signature", 0), ("Verify signature", "Signature valid?", 0),
                ("Signature valid?", "Run AI assessment", 0), ("Signature valid?", "Stop: bad signature", 1),
                ("Run AI assessment", "Run matching", 0), ("Run matching", "Get notification details", 0),
                ("Get notification details", "Send confirmation?", 0), ("Send confirmation?", "Send confirmation email", 0)]:
    link(c, a, b, o)
# any failed HTTP step goes to the error output and tells the API (so the run is tracked and retried)
for name in ("Run AI assessment", "Run matching", "Get notification details"):
    for node_ in n:
        if node_["name"] == name:
            node_["onError"] = "continueErrorOutput"
link(c, "Run AI assessment", "Tell API the run failed", 1)
link(c, "Run matching", "Tell API the run failed", 1)
link(c, "Get notification details", "Tell API the run failed", 1)
process = {"name": "HealAfrica: process registration", "nodes": n, "connections": c, "active": False, "settings": {"executionOrder": "v1", "errorWorkflow": ""},
           "meta": {"note": "Set Config values, create the two credentials, set env HA_SHARED_SECRET and NODE_FUNCTION_ALLOW_BUILTIN=crypto."}}

# ---------------- 2. retry failed runs ----------------
n2 = [node("Every 15 minutes", "n8n-nodes-base.scheduleTrigger", 1.2, [-500, 0], {"rule": {"interval": [{"field": "minutes", "minutesInterval": 15}]}}), CONFIG,
      http("Retry failed runs", [200, 0], "POST", "={{ $('Config').first().json.api_url }}/internal/runs/retry", body="{}")]
n2[1] = dict(CONFIG, position=[-250, 0])
c2 = {}
link(c2, "Every 15 minutes", "Config"); link(c2, "Config", "Retry failed runs")
retry = {"name": "HealAfrica: retry failed runs", "nodes": n2, "connections": c2, "active": False, "settings": {"executionOrder": "v1"}}

# ---------------- 3. error workflow ----------------
n3 = [node("Any workflow error", "n8n-nodes-base.errorTrigger", 1, [-300, 0], {}), dict(CONFIG, position=[-50, 0]),
      node("Email the team", "n8n-nodes-base.emailSend", 2.1, [250, 0], {
          "fromEmail": "={{ $('Config').first().json.from_email }}", "toEmail": "={{ $('Config').first().json.ops_email }}",
          "subject": "=HealAfrica automation failed: {{ $('Any workflow error').first().json.workflow.name }}", "emailFormat": "text",
          "text": "=Workflow: {{ $('Any workflow error').first().json.workflow.name }}\nStep: {{ $('Any workflow error').first().json.execution.lastNodeExecuted }}\nError: {{ $('Any workflow error').first().json.execution.error.message }}\nExecution: {{ $('Any workflow error').first().json.execution.url }}\n\nNo personal data is included in this message.",
          "options": {}}, credentials={"smtp": {"id": "REPLACE", "name": "HealAfrica SMTP"}})]
c3 = {}
link(c3, "Any workflow error", "Config"); link(c3, "Config", "Email the team")
err = {"name": "HealAfrica: error alert", "nodes": n3, "connections": c3, "active": False, "settings": {"executionOrder": "v1"}}

for fn, wf in (("process_registration.json", process), ("retry_failed_runs.json", retry), ("error_alert.json", err)):
    json.dump(wf, open(fn, "w"), indent=2, ensure_ascii=False)
print("written")
