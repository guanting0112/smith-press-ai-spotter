import requests
import base64


def image_to_base64(image_path: str) -> str:
    with open(image_path, "rb") as f:
        return base64.b64encode(f.read()).decode("utf-8")

API_URL = "https://uncommutatively-unpersuadable-an.ngrok-free.dev/api/chat"
API_KEY = "upiceollama"

headers = {
    "Content-Type": "application/json",
    "X-API-Key": API_KEY,
}

img_b64 = image_to_base64("cat.jpg")

payload = {
    "model": "gemma3:27b",
    "messages": [
        {
            "role": "user",
            "content": "Do you see a cat? Please describe it in detail.",
            "images": [img_b64]
        }
    ],
    "stream": False
}

response = requests.post(API_URL, headers=headers, json=payload, timeout=300)

print("Status:", response.status_code)
print("Raw response text:")
print(response.text)

response.raise_for_status()

resp_json = response.json()
answer = resp_json["message"]["content"]

print("\nAssistant answer:\n")
print(answer)