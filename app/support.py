"""Gemini function calling, with a deterministic, grounded response renderer."""
import httpx
from . import config
from .tracking import snapshot

def classify(data):
    status=data["status"]
    if status in ("CANCELLED","DELIVERED"):
        return "NONE"
    if data["payment_status"]!="PAID":
        return "PAYMENT_PENDING"
    if status in ("PLACED","ACCEPTED"):
        return "RESTAURANT_PREPARATION"
    if not data["rider_id"]:
        return "AWAITING_RIDER"
    if not data["rider_online"]:
        return "RIDER_OFFLINE"
    if status=="READY":
        return "AWAITING_PICKUP"
    return "IN_TRANSIT"  # No evidence of traffic or a confirmed delay.

def get_order_tool(actor,order_id):
    data=snapshot(actor,order_id)
    data["delay_reason"]=classify(data)
    return data

TOOL={"functionDeclarations":[{"name":"get_order_status",
        "description":"Retrieve current authorized order status, rider location, estimated arrival and delay classification.",
        "parameters":{"type":"OBJECT","properties":{"order_id":{"type":"STRING"}},"required":["order_id"]}}]}

def ask(actor,order_id,question):
    # Always check ownership first. Even model-supplied IDs never bypass this check.
    data=get_order_tool(actor,order_id)
    mode="local_grounded"
    if config.GEMINI_API_KEY:
        try:
            url=f"https://generativelanguage.googleapis.com/v1beta/models/{config.GEMINI_MODEL}:generateContent"
            response=httpx.post(url,headers={"x-goog-api-key":config.GEMINI_API_KEY},
                json={"contents":[{"parts":[{"text":f"Call get_order_status for order {order_id}. Customer question: {question}"}]}],
                      "tools":[TOOL],"toolConfig":{"functionCallingConfig":{"mode":"ANY","allowedFunctionNames":["get_order_status"]}}},timeout=8)
            response.raise_for_status()
            calls=[p["functionCall"] for p in response.json()["candidates"][0]["content"]["parts"] if "functionCall" in p]
            if any(call["name"]=="get_order_status" and call.get("args",{}).get("order_id")==order_id for call in calls):
                data=get_order_tool(actor,order_id)
                mode="gemini_tool_call"
        except (httpx.HTTPError,KeyError,IndexError,ValueError,ImportError,TypeError):
            pass  # Support is available even if provider quota or network fails.
    labels={"PLACED":"placed", "ACCEPTED":"being prepared", "READY":"ready for pickup",
            "PICKED_UP":"on the way", "DELIVERED":"delivered", "CANCELLED":"cancelled"}
    reasons={"PAYMENT_PENDING":"Payment is still pending.", "RESTAURANT_PREPARATION":"The restaurant has not marked the food ready.",
             "AWAITING_RIDER":"A rider has not been assigned yet.", "RIDER_OFFLINE":"The assigned rider has not sent a recent location.",
             "AWAITING_PICKUP":"A rider is assigned but pickup has not been confirmed.",
             "IN_TRANSIT":"The rider is delivering the order; no specific cause of delay is confirmed.",
             "NONE":"No active delivery delay."}
    answer=f"Your order is {labels[data['status']]}. {reasons[data['delay_reason']]}"
    if data["rider_online"] and data["rider_location"] and data["status"] in ("READY","PICKED_UP"):
        loc=data["rider_location"]
        answer+=f" Rider last reported location: {loc['lat']:.5f}, {loc['lng']:.5f}."
    if data["eta_minutes"] is not None and data["status"]!="DELIVERED":
        answer+=f" Estimated arrival: {data['eta_minutes']} minutes (approximate)."
    elif data["status"] not in ("DELIVERED","CANCELLED"):
        answer+=" An ETA is not available yet."
    return {"answer":answer,"order_id":order_id,"status":data["status"],"delay_reason":data["delay_reason"],
            "eta_seconds":data["eta_seconds"],"data":data,"mode":mode,"tool_calls":["get_order_status"]}
