import urllib.request
import json

url = 'https://api.github.com/repos/fiejk/betting-advisor/releases'
with urllib.request.urlopen(url) as response:
    data = json.loads(response.read())

latest = data[0]
print(f"Релиз: {latest['tag_name']}")
for asset in latest['assets']:
    print(f"{asset['name']}: {asset['download_count']}")