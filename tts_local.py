"""Local Arabic TTS with Piper (voice: ar_JO clartts, CC BY 4.0, ClArTTS dataset https://www.clartts.com/).
Run as a subprocess so the model memory is freed after each call: text on stdin, WAV path as argv[1]."""
import os
import sys
import wave

MODEL = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ar_JO-clartts-medium.onnx")


def main():
    from piper import PiperVoice
    text = sys.stdin.read().strip()
    voice = PiperVoice.load(MODEL)
    with wave.open(sys.argv[1], "wb") as w:
        voice.synthesize_wav(text, w)


if __name__ == "__main__":
    main()
