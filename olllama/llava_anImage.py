import base64
from openai import OpenAI

def image_file_to_data_url(path: str) -> str:
    # Read image bytes and convert to base64 data URL
    with open(path, "rb") as f:
        b64 = base64.b64encode(f.read()).decode("utf-8")
    # If your file is png, change image/jpeg to image/png
    return f"data:image/jpeg;base64,{b64}"

client = OpenAI(
    api_key="EMPTY",  # dummy value (your vLLM server is not enforcing auth)
    base_url="http://140.120.183.11:8000/v1",
)

img_url = image_file_to_data_url("cat.jpg")

resp = client.chat.completions.create(
    model="llava-hf/llava-1.5-7b-hf",
    messages=[{
        "role": "user",
        "content": [
            {"type": "text", "text": "do you see a cat? if yes, please describe the cat in details"},
            {"type": "image_url", "image_url": {"url": img_url}}
        ]
    }],
    max_tokens=200,
    temperature=0.2,
)

print(resp.choices[0].message.content)