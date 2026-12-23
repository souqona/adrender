FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg curl && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app.py dashboard.py tts_local.py memory.py llm.py tools.py connectors.py mcp_client.py agent.py ./
RUN curl -sL -o Cairo.ttf "https://github.com/google/fonts/raw/main/ofl/cairo/Cairo%5Bslnt%2Cwght%5D.ttf"
RUN curl -fsSL -o ar_JO-clartts-medium.onnx "https://huggingface.co/rhasspy/piper-voices/resolve/main/ar/ar_JO/clartts/medium/ar_JO-clartts-medium.onnx" && curl -fsSL -o ar_JO-clartts-medium.onnx.json "https://huggingface.co/rhasspy/piper-voices/resolve/main/ar/ar_JO/clartts/medium/ar_JO-clartts-medium.onnx.json"
EXPOSE 7860
CMD ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "7860"]
