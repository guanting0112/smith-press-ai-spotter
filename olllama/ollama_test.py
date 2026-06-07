import requests
import json

###3090 in B11
# API_URL = "http://140.120.183.11/api/chat"   # your Nginx → Ollama URL
# API_KEY = "MY_CLASS_KEY_2025"                # same as in Nginx

###Pro6000 in B11
API_URL = "https://uncommutatively-unpersuadable-an.ngrok-free.dev/api/chat"   
API_KEY = "upiceollama"


headers = {
    "Content-Type": "application/json",
    "X-API-Key": API_KEY,
}

data = {
    # "model": "llama3", 
    "model": "llama3.2:latest",
    "messages": [
        {
            "role": "system", #The “role” defines the role that Ollama (the AI) plays
            "content": "You are a teaching assistant helping second-year engineering students."
        },
        {
            "role": "user",
            "content": "Explain dynamic memory allocation in C++ in simple terms."
        },
    ],
    # 🔴 IMPORTANT: disable streaming so we get ONE JSON object
    "stream": False,
}

response = requests.post(API_URL, headers=headers, data=json.dumps(data))

print("Status:", response.status_code)
print("Raw response text (for debugging):")
print(response.text)  # helpful if something is wrong

response.raise_for_status()  # raise error if HTTP status not 2xx

resp_json = response.json()
answer = resp_json["message"]["content"]
print("\nAssistant answer:\n", answer)
