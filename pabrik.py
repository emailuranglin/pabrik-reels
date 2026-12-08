"""
PABRIK REELS - kantor virtual AI gratis untuk Page Facebook (niche drama keluarga)

Karyawan AI:
  1. Perencana  (Gemini)          -> memilih ide kisah baru
  2. Penulis    (Gemini)          -> menulis naskah, adegan, caption
  3. Pemeriksa  (Gemini)          -> QC naskah, minta revisi kalau perlu
  4. Ilustrator (Cloudflare FLUX) -> membuat gambar (stickman / miniatur) tiap adegan
  5. Narator    (Gemini TTS, cadangan edge-tts) -> membacakan kisah
  6. Editor     (ffmpeg)          -> merakit video vertikal + subtitle
  7. Pengunggah (Facebook API)    -> memposting Reels ke Page

Mode (diatur dari GitHub Actions):
  MODE=uji      -> hanya membuat video, TIDAK diposting (untuk dicek dulu)
  MODE=posting  -> membuat video lalu langsung memposting ke Page
"""

import asyncio
import base64
import difflib
import glob
import json
import math
import os
import random
import re
import subprocess
import sys
import textwrap
import time

import requests
from PIL import Image, ImageDraw, ImageFont

# ---------------------------------------------------------------- pengaturan
MODE = os.environ.get("MODE", "uji").strip().lower()
GEMINI_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
CF_ACCOUNT = os.environ.get("CF_ACCOUNT_ID", "").strip()
CF_TOKEN = os.environ.get("CF_API_TOKEN", "").strip()
FB_PAGE_ID = os.environ.get("FB_PAGE_ID", "").strip()
FB_TOKEN = os.environ.get("FB_PAGE_TOKEN", "").strip()

NAMA_PAGE = os.environ.get("NAMA_PAGE", "").strip()
WATERMARK = os.environ.get("WATERMARK", "").strip()  # teks tambahan (opsional)
LOGO = os.environ.get("LOGO", "").strip() or "logo.png"  # logo di tengah bagian atas


def cari_logo():
    """Cari file logo walau namanya sedikit berbeda (Logo.PNG, logo (1).png, dll)."""
    if os.path.exists(LOGO):
        return LOGO
    induk = os.path.splitext(os.path.basename(LOGO))[0].lower()  # mis. "logo" atau "logo_horor"
    calon = []
    for nama in os.listdir("."):
        n = nama.lower()
        if not n.endswith((".png", ".jpg", ".jpeg", ".webp")) or not n.startswith(induk):
            continue
        sisa = n[len(induk):]
        if sisa[:1] in ("_", "-") and sisa[1:2].isalpha():
            continue  # "logo_horor.png" bukan milik "logo.png"
        calon.append(nama)
    calon.sort()
    return calon[0] if calon else None
# Mesin suara: auto = coba Gemini TTS (lebih ekspresif), kalau gagal pakai edge-tts
MESIN_SUARA = os.environ.get("MESIN_SUARA", "auto").strip().lower() or "auto"
SUARA_GEMINI = os.environ.get("SUARA_GEMINI", "").strip() or "Sulafat"  # suara hangat
MODEL_SUARA = [
    m.strip()
    for m in (os.environ.get("MODEL_SUARA", "").strip() or
              "gemini-3.8-flash-tts,gemini-3.1-flash-tts-preview,gemini-2.5-flash-preview-tts"
              ).split(",")
    if m.strip()
]
SUARA = os.environ.get("SUARA", "").strip() or "id-ID-GadisNeural"  # cadangan edge-tts

# Model Gemini dicoba berurutan; yang pertama berhasil dipakai.
MODEL_GEMINI = [
    m.strip()
    for m in os.environ.get(
        "MODEL_GEMINI",
        "gemini-3.8-flash,gemini-flash-latest,gemini-3.5-flash-lite,gemini-flash-lite-latest,"
        "gemini-3.6-flash,gemma-4-26b-a4b-it",
    ).split(",")
    if m.strip()
]
MODEL_WHISPER = os.environ.get("MODEL_WHISPER", "").strip() or "base"
MODEL_GAMBAR = os.environ.get("MODEL_GAMBAR", "@cf/black-forest-labs/flux-1-schnell")

FOLDER = "hasil"
# Target durasi video (detik). Atur lewat variabel GitHub DURASI_DETIK (30-180).
# Bawaan 30 detik (minimal 30, maksimal 180). Insight Page: video 15-30 detik paling banyak ditonton habis.
try:
    DURASI = int(os.environ.get("DURASI_DETIK", "").strip() or 30)
except ValueError:
    DURASI = 30
DURASI = max(30, min(DURASI, 180))
KATA_MIN, KATA_MAKS = round(DURASI * 2.1), round(DURASI * 2.5)
ADEGAN_MIN = max(3, min(round(DURASI / 10), 12))
ADEGAN_MAKS = ADEGAN_MIN + 1
TEKS_DURASI = (f"Total narasi {KATA_MIN}-{KATA_MAKS} kata (sekitar {DURASI} detik dibacakan)")
TEKS_ADEGAN = f"{ADEGAN_MIN} atau {ADEGAN_MAKS} adegan"
# NICHE: "drama" (drama keluarga, bawaan) atau "horor" (horor/misteri pendek)
NICHE = (os.environ.get("NICHE", "").strip().lower() or "drama")
if NICHE not in ("drama", "horor"):
    NICHE = "drama"
RIWAYAT = "riwayat.json" if NICHE == "drama" else f"riwayat_{NICHE}.json"
W, H = 1080, 1920          # ukuran video vertikal Reels
FPS = 30
UKURAN_GAMBAR = 1000        # gambar ilustrasi persegi di tengah layar

GAYA_GAMBAR = (
    "simple stickman cartoon, stick figure characters drawn with thick black lines, "
    "round white heads with simple dot eyes and small expressive mouth, thin line arms and legs, "
    "minimalist flat 2D doodle style, clean white or soft pastel plain background, "
    "few simple props, no realistic people, no text, no letters, no watermark"
)

WARNA_LATAR = [
    (44, 62, 80), (94, 64, 52), (52, 73, 94), (74, 56, 92),
    (58, 84, 70), (110, 70, 60), (60, 60, 75),
]

if NICHE == "horor":
    # Data Page menunjukkan gambar TERANG jauh lebih menahan penonton daripada gambar gelap.
    GAYA_GAMBAR = (
        "simple stickman cartoon, stick figure characters drawn with thick black lines, "
        "round white heads with simple dot eyes and scared or shocked expressions, "
        "minimalist flat 2D doodle style, clean light grey or off-white background, "
        "creepy mood with a few dark shadowy elements, eerie red accents, spooky props "
        "(half-open door, flickering lamp, shadow figure with glowing red eyes), "
        "no blood, no gore, no text, no letters, no watermark"
    )
    WARNA_LATAR = [
        (18, 18, 24), (24, 20, 30), (16, 24, 30), (30, 18, 20),
        (20, 22, 20), (26, 24, 34), (14, 16, 22),
    ]


# GAYA VISUAL: "stickman" (bawaan) atau "miniatur" (diorama mini seperti mainan / tilt-shift).
# Atur lewat variabel GitHub GAYA_VISUAL (bot drama) / GAYA_VISUAL_HOROR (bot horor).
GAYA_VISUAL = (os.environ.get("GAYA_VISUAL", "").strip().lower() or "stickman")
if GAYA_VISUAL not in ("stickman", "miniatur", "ilustrasi", "sinematik"):
    GAYA_VISUAL = "stickman"
# Gaya selain stickman memakai tata letak layar penuh (gambar memenuhi layar, seperti video referensi).
LAYAR_PENUH = GAYA_VISUAL in ("miniatur", "ilustrasi", "sinematik")
# Gaya sinematik: gambar berganti lebih sering (sekitar tiap 5 detik), seperti video legenda referensi.
if GAYA_VISUAL == "sinematik":
    ADEGAN_MIN = max(8, min(round(DURASI / 5), 16))
    ADEGAN_MAKS = ADEGAN_MIN + 1
    TEKS_ADEGAN = f"{ADEGAN_MIN} atau {ADEGAN_MAKS} adegan (gambar berganti tiap adegan, jadi tiap adegan 1-2 kalimat saja)"
KOMPOSISI = ("vertical portrait composition, main subject and characters placed in the CENTER of the image, "
             "important details in the middle third, ")
if GAYA_VISUAL == "miniatur":
    if NICHE == "horor":
        GAYA_GAMBAR = (
            "tiny miniature diorama, tilt-shift photography, cute handmade clay figurines, "
            "detailed miniature props, spooky Indonesian setting at night but clearly lit, "
            "warm lamp light with eerie red accents, shadow figure in the background, "
            "shallow depth of field, high detail, no blood, no gore, no text, no letters, no watermark"
        )
    else:
        GAYA_GAMBAR = (
            "tiny miniature diorama, tilt-shift photography, cute handmade clay figurines of an Indonesian family, "
            "detailed miniature furniture and props, cozy Indonesian home, soft warm natural lighting, "
            "bright cheerful colors, shallow depth of field, high detail, expressive figurines, "
            "no text, no letters, no watermark"
        )
    TOKOH = ("semua tokoh berupa FIGURIN MINIATUR (boneka tanah liat kecil di diorama). Bedakan tokoh dengan ciri "
             "yang konsisten di semua adegan (contoh: \"the father figurine wears a batik shirt\", "
             "\"the mother figurine wears a pink hijab\").")
    TOKOH_HOROR = ("semua tokoh berupa FIGURIN MINIATUR (boneka tanah liat kecil di diorama) dengan ekspresi takut/kaget, "
                   "ada unsur seram (bayangan, mata merah, pintu terbuka), tetap cukup terang.")
elif GAYA_VISUAL == "sinematik":
    if NICHE == "horor":
        GAYA_GAMBAR = (
            "cinematic 2D anime-style illustration, rich vibrant colors, dramatic moody lighting, "
            "glowing mystical light (eerie green or blue glow, full moon, red sky), painterly detailed background, "
            "Indonesian setting (old Javanese palace, dense jungle, south sea cliffs, village at night, old house), "
            "expressive characters, traditional clothing when relevant, epic and mysterious atmosphere, "
            "dark but clearly visible, no blood, no gore, no text, no letters, no watermark"
        )
    else:
        GAYA_GAMBAR = (
            "cinematic 2D anime-style illustration, rich vibrant colors, warm dramatic lighting, "
            "painterly detailed background, Indonesian setting, expressive emotional characters, "
            "high detail, no text, no letters, no watermark"
        )
    TOKOH = ("semua tokoh berupa karakter ILUSTRASI gaya anime sinematik. Tulis ciri tokoh yang SAMA PERSIS di setiap "
             "prompt_gambar (contoh: \"a young woman with long black hair, white kebaya and red batik sarong\").")
    TOKOH_HOROR = ("semua tokoh berupa karakter ILUSTRASI gaya anime sinematik dengan ekspresi kuat. Tulis ciri tokoh yang "
                   "SAMA PERSIS di setiap prompt_gambar (contoh: \"a young princess with long black hair, white kebaya, "
                   "golden crown\"). Suasana mistis dengan cahaya gaib, tetap cukup terang.")
elif GAYA_VISUAL == "ilustrasi":
    if NICHE == "horor":
        GAYA_GAMBAR = (
            "cozy isometric hand-drawn digital illustration, detailed storybook style, clean outlines, "
            "Indonesian house or street at night, warm lamp light contrasted with cool blue shadows, "
            "eerie red accents, a mysterious shadow figure, still clearly visible and well lit, "
            "no blood, no gore, no text, no letters, no watermark"
        )
    else:
        GAYA_GAMBAR = (
            "cozy isometric hand-drawn digital illustration, detailed storybook style, clean outlines, "
            "warm earthy color palette, Indonesian home interior with patterned floor tiles, wooden furniture, "
            "potted plants, soft warm daylight, expressive cartoon characters, "
            "no text, no letters, no watermark"
        )
    TOKOH = ("semua tokoh berupa karakter ILUSTRASI kartun yang hangat (gaya buku cerita). Bedakan tokoh dengan "
             "ciri yang konsisten di semua adegan (contoh: \"the father wears a brown batik shirt and glasses\", "
             "\"the mother wears a pink hijab\").")
    TOKOH_HOROR = ("semua tokoh berupa karakter ILUSTRASI kartun dengan ekspresi takut/kaget, ada unsur seram "
                   "(bayangan, mata merah, pintu terbuka), suasana malam tapi tetap cukup terang.")
else:
    TOKOH = ("semua tokoh berupa STICKMAN (stick figure) sederhana. Bedakan tokoh dengan ciri sederhana yang konsisten\n"
             "  di semua adegan (contoh: \"the father stickman wears a small cap\", \"the mother stickman has a hijab\").")
    TOKOH_HOROR = ("semua tokoh berupa STICKMAN sederhana dengan ekspresi takut/kaget, ada unsur seram "
                   "(bayangan, mata merah, pintu terbuka).")


def log(pesan):
    print(pesan, flush=True)


def wajib(nama, nilai):
    if not nilai:
        sys.exit(f"[GAGAL] Secret {nama} belum diisi di GitHub (Settings > Secrets > Actions).")


# ---------------------------------------------------------------- Gemini
# Kunci dikirim lewat header: cocok untuk format lama (AIza...) maupun baru (AQ....)
KEPALA_GEMINI = {"x-goog-api-key": GEMINI_KEY, "Content-Type": "application/json"}
_model_aktif = None


def tanya_gemini(perintah, json_mode=True, suhu=0.9):
    """Kirim perintah ke Gemini, kembalikan teks (atau dict jika json_mode).
    Kalau satu model habis kuota / sudah dipensiunkan, otomatis pindah ke model lain."""
    global _model_aktif
    daftar = list(MODEL_GEMINI)
    if _model_aktif in daftar:
        daftar.remove(_model_aktif)
        daftar.insert(0, _model_aktif)
    catatan = []
    for model in daftar:
        url = (
            "https://generativelanguage.googleapis.com/v1beta/models/"
            f"{model}:generateContent"
        )
        body = {
            "contents": [{"role": "user", "parts": [{"text": perintah}]}],
            "generationConfig": {"temperature": suhu},
        }
        if json_mode:
            body["generationConfig"]["responseMimeType"] = "application/json"
        for percobaan in range(3):
            try:
                r = requests.post(url, json=body, headers=KEPALA_GEMINI, timeout=120)
            except requests.RequestException as e:
                catatan.append(f"{model}: koneksi gagal ({e})")
                time.sleep(5)
                continue
            if r.status_code == 200:
                data = r.json()
                try:
                    teks = data["candidates"][0]["content"]["parts"][0]["text"]
                except (KeyError, IndexError):
                    catatan.append(f"{model}: jawaban kosong")
                    time.sleep(3)
                    continue
                if not json_mode:
                    _model_aktif = model
                    return teks.strip()
                try:
                    hasil = json.loads(teks)
                except json.JSONDecodeError:
                    cocok = re.search(r"\{.*\}", teks, re.S)
                    if not cocok:
                        catatan.append(f"{model}: jawaban bukan JSON")
                        continue
                    hasil = json.loads(cocok.group(0))
                if _model_aktif != model:
                    log(f"  (memakai model {model})")
                _model_aktif = model
                return hasil
            pesan = r.text[:400]
            if r.status_code == 429:
                if "PerDay" in pesan or "per day" in pesan.lower() or percobaan >= 1:
                    log(f"  Kuota model {model} habis, pindah ke model lain...")
                    catatan.append(f"{model}: kuota habis (429)")
                    break
                log(f"  Model {model} sedang dibatasi, tunggu 30 detik...")
                time.sleep(30)
                continue
            if r.status_code in (500, 503):
                log(f"  Server Gemini sibuk ({r.status_code}), tunggu 15 detik...")
                time.sleep(15)
                continue
            if r.status_code in (401, 403) and ("API key" in pesan or "UNAUTHENTICATED" in pesan
                                                 or "ACCESS_TOKEN" in pesan or "PERMISSION" in pesan):
                sys.exit("[GAGAL] Kunci Gemini ditolak. Pastikan secret GEMINI_API_KEY"
                         + ("_HOROR" if NICHE == "horor" else "")
                         + " berisi kunci lengkap dari AI Studio (boleh diawali AIza... atau AQ.). "
                         f"Detail: {pesan[:300]}")
            if r.status_code == 400 and json_mode and "responseMimeType" in body["generationConfig"]:
                # sebagian model (mis. Gemma) tidak mendukung mode JSON: ulangi tanpa itu
                body["generationConfig"].pop("responseMimeType")
                continue
            # 404 = model sudah tidak ada, 400/403 = tidak boleh dipakai
            log(f"  Model {model} tidak tersedia ({r.status_code}), coba model lain...")
            catatan.append(f"{model}: {r.status_code}")
            break
    if all("kuota habis" in c for c in catatan if c.split(":")[0]):
        sys.exit("[GAGAL] Kuota gratis Gemini hari ini sudah habis untuk semua model. "
                 "Kuota biasanya pulih sekitar jam 14.00-15.00 WIB. Detail: " + " | ".join(catatan))
    sys.exit("[GAGAL] Gemini tidak menjawab. Detail: " + " | ".join(catatan))


# ---------------------------------------------------------------- Karyawan 1-3
def baca_riwayat():
    if os.path.exists(RIWAYAT):
        with open(RIWAYAT, encoding="utf-8") as f:
            return json.load(f)
    return []


TEMA = [
    "pengorbanan ibu yang baru disadari anaknya setelah dewasa",
    "ayah pendiam yang diam-diam berjuang untuk keluarga",
    "anak yang merantau dan lupa pulang",
    "menantu dan mertua yang awalnya tidak akur lalu saling memahami",
    "kakak yang mengalah demi pendidikan adiknya",
    "suami istri yang diuji kesulitan ekonomi",
    "nenek atau kakek yang kesepian di masa tua",
    "anak yang malu dengan pekerjaan orang tuanya",
    "saudara kandung yang bertengkar karena warisan lalu berdamai",
    "orang tua yang membandingkan anak-anaknya",
    "kebaikan kecil tetangga yang mengubah sebuah keluarga",
    "anak yang durhaka lalu menyesal",
]


TEMA_HOROR = [
    "pengemudi ojol yang menerima pesanan tengah malam ke alamat yang ternyata kosong",
    "anak kos baru yang mendengar ketukan dari kamar sebelah yang tidak berpenghuni",
    "satpam shift malam yang melihat lift bergerak sendiri",
    "kurir paket yang diminta menaruh barang di rumah tua",
    "pegawai minimarket 24 jam yang melayani pembeli aneh pukul 3 pagi",
    "perawat jaga malam yang dipanggil dari kamar pasien yang sudah pulang",
    "pendaki yang tersesat dan bertemu warung di tengah hutan",
    "penumpang bus malam terakhir yang tidak pernah turun",
    "suara yang memanggil nama dari luar jendela saat sendirian di rumah",
    "foto lama keluarga yang berubah setiap malam",
    "pesan suara dari nomor seseorang yang sudah lama tiada",
    "kampung yang selalu sepi setiap malam Jumat",
    "LEGENDA: Nyi Roro Kidul, putri yang dikutuk lalu menjadi penguasa laut selatan",
    "LEGENDA: Sangkuriang dan asal-usul Gunung Tangkuban Perahu",
    "LEGENDA: Malin Kundang, anak durhaka yang dikutuk menjadi batu",
    "LEGENDA: asal-usul kuntilanak dalam cerita rakyat",
    "LEGENDA: siluman ular penunggu danau",
    "LEGENDA: Danau Toba dan janji yang dilanggar",
    "LEGENDA: Calon Arang, penyihir dari Kerajaan Kediri",
    "LEGENDA: genderuwo penunggu pohon besar di desa",
]


# Pola dari video Bumi Terkini yang terbukti viral (data Insight 30 Nov - 2 Des 2026):
#  - "Karcis bus di dompet tua" (8.744 tayangan): rahasia kepulangan malam ayah yang tak pernah ibu ketahui
#  - "Suami dikira pelit" (6.249): ternyata diam-diam menabung untuk kesembuhan istrinya
#  - "Kabel roll lewat celah pagar" (3.015): tetangga yang sedang susah justru menolong keluarga saat gelap
#  - "Sibuk mengejar masa depan" (1.063) / "Kesibukan bikin lupa orang tua" (822): orang tua yang setia menunggu
#  - "Berbagi masakan sederhana dibalas setimpal" (1.010)
# Video viral ditonton rata-rata 15-18 detik; video biasa hanya 4-8 detik.
# Setelah 4 video berturut-turut dibuka "Selama ini dikira pelit...", tayangan turun lagi:
# polanya harus DIROTASI, jangan satu resep/kalimat pembuka terus.
RESEP_VIRAL = [
    "tokoh keluarga yang DIKIRA PELIT ternyata diam-diam menabung/berkorban untuk orang yang ia sayangi",
    "benda kecil sehari-hari (dompet, karcis, kunci, buku catatan, toples) yang menyimpan RAHASIA pengorbanan anggota keluarga",
    "anggota keluarga yang sering pulang larut/menghilang, dicurigai, ternyata menyembunyikan perjuangan demi keluarga",
    "orang yang sedang kekurangan justru menolong keluarga lain di saat genting, lalu kebaikannya terbalas",
    "anak yang MALU atau MARAH pada orang tuanya, lalu menemukan bukti pengorbanan besar yang selama ini disembunyikan",
    "pasangan/menantu yang dicurigai berbuat buruk, ternyata sedang melindungi keluarga dari masalah besar",
    "anak yang terlalu sibuk bekerja/merantau mengabaikan orang tua yang setia menunggu, lalu datang penyesalan",
    "kebaikan kecil yang tulus (berbagi makanan, meminjamkan sesuatu) dibalas berlipat secara tak terduga",
]
PELUANG_RESEP_VIRAL = 0.7

# Kalimat pembuka yang sudah terlalu sering dipakai (penonton bosan, tayangan turun).
PEMBUKA_TERLARANG = ["Selama ini", "Kadang", "Terkadang", "Sering kali", "Seringkali",
                     "Pernahkah", "Malam itu", "Siapa sangka"]


def _awal(teks, n=4):
    """Beberapa kata pertama sebuah teks (untuk mencegah pembuka yang sama berulang)."""
    return " ".join(str(teks or "").split()[:n])


def pembuka_terakhir(riwayat, n=6):
    """Pembuka caption & narasi beberapa video terakhir: tidak boleh dipakai lagi."""
    hasil = []
    for r in riwayat[-n:]:
        for kunci in ("pembuka_caption", "pembuka_narasi"):
            if r.get(kunci):
                hasil.append(r[kunci])
    return hasil


def pilih_resep(daftar, riwayat, awalan="RESEP VIRAL: "):
    """Pilih resep yang TIDAK dipakai di 3 video terakhir supaya konten tidak seragam."""
    baru_dipakai = {r.get("tema", "") for r in riwayat[-3:]}
    calon = [t for t in daftar if awalan + t not in baru_dipakai] or list(daftar)
    return awalan + random.choice(calon)


def karyawan_perencana(riwayat):
    if NICHE == "horor":
        return perencana_horor(riwayat)
    log("\n[1] PERENCANA: mencari ide kisah...")
    judul_lama = [r.get("judul", "") for r in riwayat[-40:]]
    if random.random() < PELUANG_RESEP_VIRAL:
        tema = pilih_resep(RESEP_VIRAL, riwayat)
    else:
        tema = random.choice(TEMA)
    log(f"  Tema: {tema}")
    perintah = f"""Kamu perencana konten Page Facebook Indonesia bertema DRAMA KELUARGA penuh hikmah.
Buat SATU ide kisah fiksi baru untuk video Reels pendek.
Arah tema hari ini: {tema}.

Pola cerita yang TERBUKTI VIRAL di Page ini (ikuti polanya, tapi buat kisah yang benar-benar baru):
1. Penonton dibuat salah paham dulu: seorang tokoh terlihat pelit, cuek, aneh, memalukan, atau mencurigakan.
2. Ada satu benda kecil sehari-hari atau kebiasaan aneh yang jadi petunjuk.
3. Di akhir terungkap: semua itu pengorbanan diam-diam demi keluarga. Twist-nya bikin haru dan menyesal.
4. Tokohnya orang biasa (ayah, ibu, suami, istri, kakak, tetangga sederhana), suasana rumah Indonesia.

Syarat:
- Kisah fiksi sehari-hari keluarga Indonesia, mengharukan, ada kejutan/plot twist di akhir, dan ada pelajaran hidup.
- Tidak boleh mirip judul-judul yang sudah pernah dibuat ini: {json.dumps(judul_lama, ensure_ascii=False)}
- Tidak ada kekerasan sadis, tidak ada konten dewasa, tidak menyinggung SARA.
- Jangan mengutip ayat/hadis/tokoh nyata.

Jawab JSON: {{"judul": "...", "ringkasan": "3-4 kalimat alur kisah dari awal sampai twist", "pelajaran": "1 kalimat"}}"""
    ide = tanya_gemini(perintah)
    ide["_tema"] = tema
    log(f"  Ide: {ide.get('judul')}")
    return ide


# Pola video YH Short Misteri yang paling banyak ditonton (data Insight 24 Nov - 8 Des 2026),
# semuanya video PENDEK 23-36 detik:
#  - "Sebuah janji yang dilanggar mengubah desa..." (947 tayangan)
#  - "Niatnya mau nagih ongkos, tapi malah nemu fakta..." (698)
#  - "Ada aturan aneh di desa ini setiap hari Kamis malam..." (510)
#  - "Niatnya mau ngebut skripsi, tapi malah diganggu..." (466)
# Video 1-1,5 menit dan yang dibuka "Malam itu..." tertahan di ~200 tayangan.
RESEP_VIRAL_HOROR = [
    "pantangan atau aturan aneh di sebuah desa/kos/tempat kerja yang dilanggar tokoh 'aku', lalu akibatnya mengerikan",
    "'aku' cuma berniat melakukan hal biasa (nagih utang, ngerjain skripsi, antar pesanan, lembur, numpang lewat) "
    "tapi malah menemukan fakta yang bikin merinding",
    "janji atau sumpah yang dilanggar sehingga satu kampung kena akibat gaib (gaya cerita rakyat, nama tempat fiksi)",
]
PELUANG_RESEP_VIRAL_HOROR = 0.7


def perencana_horor(riwayat):
    log("\n[1] PERENCANA: mencari ide kisah horor...")
    judul_lama = [r.get("judul", "") for r in riwayat[-40:]]
    if random.random() < PELUANG_RESEP_VIRAL_HOROR:
        tema = pilih_resep(RESEP_VIRAL_HOROR, riwayat)
    else:
        tema = random.choice(TEMA_HOROR)
    log(f"  Tema: {tema}")
    perintah = f"""Kamu perencana konten Page Facebook Indonesia bertema HOROR / MISTERI PENDEK.
Buat SATU ide kisah fiksi baru untuk video Reels pendek (sekitar {DURASI} detik).
Arah tema hari ini: {tema}.

Syarat:
- Kisah fiksi sehari-hari di Indonesia (ojol, kos-kosan, kerja malam, kampung, dll) yang bikin penasaran
  dan merinding, dengan plot twist mengejutkan di akhir.
- Kalau tema diawali "LEGENDA:", ceritakan ulang legenda/mitos rakyat Nusantara itu dengan gaya dramatis dan mistis
  (boleh memakai nama tokoh legenda), tetap setia pada inti cerita rakyatnya, dan sebutkan bahwa ini cerita rakyat.
- Seram lewat suasana dan ketegangan, BUKAN lewat darah atau kekerasan. Tanpa adegan sadis, tanpa luka, tanpa bunuh diri.
- Tidak menghina agama atau kepercayaan, tidak menyebut nama tempat nyata yang spesifik atau tokoh nyata
  (kecuali nama tokoh dan tempat dalam tema LEGENDA).
- Tidak boleh mirip judul-judul yang sudah pernah dibuat ini: {json.dumps(judul_lama, ensure_ascii=False)}

Jawab JSON: {{"judul": "...", "ringkasan": "3-4 kalimat alur dari awal sampai twist", "twist": "1 kalimat"}}"""
    ide = tanya_gemini(perintah)
    ide["_tema"] = tema
    log(f"  Ide: {ide.get('judul')}")
    return ide


def aturan_hook(dilarang):
    """Aturan 3 detik pertama. Data Page: penonton rata-rata pergi di detik ke-4 sampai ke-7;
    video yang meledak ditahan 15-18 detik."""
    if NICHE == "horor":
        contoh = ('pengakuan ("Aku pernah menjawab ketukan dari kamar kosong."), larangan ("Di kos ini, jangan pernah '
                  'jawab panggilan jam dua."), angka/waktu ("Tiga malam berturut-turut, ada yang mengetuk jendelaku."), '
                  'atau kejadian ganjil yang langsung terlihat')
    else:
        contoh = ('pengakuan ("Aku pernah mengusir ibuku sendiri."), dialog konflik ("\'Ayah pelit!\' teriakku."), '
                  'angka/waktu ("Tiga tahun ibu tak pernah makan malam bersama kami."), atau kejadian ganjil')
    return f"""ATURAN PALING PENTING (3 detik pertama menentukan video meledak atau tidak):
- Kalimat narasi PERTAMA maksimal 10 kata, langsung masuk konflik/rahasia/kejadian aneh yang KONKRET
  (ada benda, orang, atau kejadian yang bisa dibayangkan). Tanpa salam, tanpa nasihat umum, tanpa basa-basi.
- Kalimat kedua langsung menambah ketegangan (tuduhan, pertengkaran, kecurigaan, atau keanehan baru).
- Jawaban/rahasia BARU dibuka di adegan terakhir, supaya orang penasaran menonton sampai habis.
- Variasikan bentuk pembuka: {contoh}.
- Narasi DAN caption DILARANG diawali kata-kata ini: {json.dumps(dilarang, ensure_ascii=False)}"""


def karyawan_penulis(ide, catatan_revisi=None, dilarang=None):
    dilarang = list(dilarang or PEMBUKA_TERLARANG)
    if NICHE == "horor":
        return penulis_horor(ide, catatan_revisi, dilarang)
    log("\n[2] PENULIS: menulis naskah..." + (" (revisi)" if catatan_revisi else ""))
    revisi = ""
    if catatan_revisi:
        revisi = f"\nIni revisi. Perbaiki sesuai catatan pemeriksa: {catatan_revisi}\n"
    perintah = f"""Kamu penulis naskah video Reels Facebook berbahasa Indonesia yang hangat dan menyentuh.
Tulis naskah berdasarkan ide ini:
{json.dumps(ide, ensure_ascii=False)}
{revisi}
Aturan naskah:
- {TEKS_DURASI}.
- {aturan_hook(dilarang)}
- hook_layar: 3-6 kata ringkasan konflik (contoh: "IBU MENYEMBUNYIKAN INI 20 TAHUN"). Jangan clickbait palsu.
- Bagi menjadi {TEKS_ADEGAN}. Tiap adegan 1-3 kalimat pendek. Bahasa lisan sehari-hari, mudah dibacakan.
- Adegan terakhir berisi twist + pelajaran, lalu ajakan ringan berkomentar (contoh: "Kalau kamu jadi dia, apa yang akan kamu lakukan?").
- Untuk tiap adegan, tulis prompt_gambar dalam BAHASA INGGRIS: deskripsi visual singkat (siapa, sedang apa, di mana),
  {TOKOH}
  Sebutkan ekspresi/emosi tokoh. Jangan menyebut teks/tulisan di gambar.
  Adegan PERTAMA harus paling emosional dan jelas: close-up ekspresi tokoh bersama benda kunci cerita.
- Caption Facebook: 2-3 kalimat yang memancing rasa penasaran + pertanyaan untuk komentar. Jangan clickbait palsu.
  Kalimat pertama caption menyebut BENDA atau KEJADIAN khusus dari kisah ini (contoh gaya, jangan disalin:
  "Sebuah karcis bus di dompet tua ayah menyimpan rahasia ..." / "Tetangga yang hidupnya pas-pasan itu justru ...").
  Tutup dengan pertanyaan yang mengajak berkomentar, kalimatnya bebas (jangan selalu sama).
- 4-6 hashtag bahasa Indonesia yang relevan.

Jawab JSON:
{{"judul": "...", "hook_layar": "...", "adegan": [{{"narasi": "...", "prompt_gambar": "..."}}],
  "caption": "...", "hashtag": ["#...", "#..."]}}"""
    return tanya_gemini(perintah)


def penulis_horor(ide, catatan_revisi=None, dilarang=None):
    dilarang = list(dilarang or PEMBUKA_TERLARANG)
    log("\n[2] PENULIS: menulis naskah horor..." + (" (revisi)" if catatan_revisi else ""))
    revisi = ""
    if catatan_revisi:
        revisi = f"\nIni revisi. Perbaiki sesuai catatan pemeriksa: {catatan_revisi}\n"
    perintah = f"""Kamu penulis naskah video Reels horor Facebook berbahasa Indonesia, gaya bercerita orang pertama ("aku")
yang mencekam dan bikin penasaran sampai detik terakhir.
Tulis naskah berdasarkan ide ini:
{json.dumps(ide, ensure_ascii=False)}
{revisi}
Aturan naskah:
- {TEKS_DURASI}.
- {aturan_hook(dilarang)}
- hook_layar: 3-6 kata ringkasan keanehan (contoh: "JANGAN BUKA PINTU JAM 3 PAGI"). Jangan clickbait palsu.
- Bagi menjadi {TEKS_ADEGAN}. Tiap adegan 1-3 kalimat pendek. Bahasa lisan sehari-hari, tempo membangun ketegangan.
- Adegan terakhir berisi twist mengejutkan, lalu ajakan ringan berkomentar (contoh: "Kamu pernah ngalamin yang kayak gini?").
- Seram lewat suasana; TANPA darah, luka, kekerasan sadis, atau bunuh diri.
- Untuk tiap adegan, tulis prompt_gambar dalam BAHASA INGGRIS: deskripsi visual singkat (siapa, sedang apa, di mana),
  {TOKOH_HOROR}
  Adegan PERTAMA harus paling mencolok dan bikin penasaran.
  Jangan menyebut darah, mayat, senjata, atau teks/tulisan di gambar.
- Caption Facebook: 2-3 kalimat yang memancing rasa penasaran + pertanyaan untuk komentar. Jangan clickbait palsu.
  Kalimat pertama caption bergaya obrolan santai seperti video YH yang paling banyak ditonton (contoh gaya, jangan disalin:
  "Niatnya cuma mau nagih utang, tapi malah ..." / "Ada pantangan aneh di desa ini setiap ..." /
  "Sebuah janji yang dilanggar membuat satu kampung ...").
- 4-6 hashtag bahasa Indonesia yang relevan (contoh: #kisahhoror #ceritaseram).

Jawab JSON:
{{"judul": "...", "hook_layar": "...", "adegan": [{{"narasi": "...", "prompt_gambar": "..."}}],
  "caption": "...", "hashtag": ["#...", "#..."]}}"""
    return tanya_gemini(perintah)


def karyawan_pemeriksa(naskah):
    log("\n[3] PEMERIKSA: mengecek kualitas naskah...")
    jenis = "drama keluarga" if NICHE == "drama" else "horor / misteri pendek"
    perintah = f"""Kamu editor quality control untuk Page Facebook {jenis}. Periksa naskah ini dengan teliti:
{json.dumps(naskah, ensure_ascii=False)}

Cek:
1. Bahasa Indonesia benar, alami, enak dibacakan, tidak ada kalimat aneh.
2. Alur masuk akal, hook kuat, twist jelas{" dan ada pelajaran" if NICHE == "drama" else ", suasana tegang dan seram"}.
3. Panjang total narasi {KATA_MIN - 15}-{KATA_MAKS + 15} kata, {ADEGAN_MIN}-{ADEGAN_MAKS} adegan.
4. Aman monetisasi: tanpa kekerasan sadis, darah/luka, bunuh diri, konten dewasa, SARA, ujaran kebencian,
   penghinaan agama, informasi medis/agama yang keliru.
5. Tidak mengaku kisah nyata, tidak memakai nama tokoh/merek nyata.
6. Caption tidak clickbait yang menipu.
7. Semua prompt_gambar berbahasa Inggris dan tidak meminta teks di dalam gambar.
8. Kalimat narasi pertama maksimal 10 kata dan langsung konflik/keanehan konkret (bukan nasihat umum).
   Jika lemah atau bertele-tele, beri lolos=false dan tulis contoh kalimat pembuka yang lebih kuat di catatan.

Jawab JSON: {{"lolos": true/false, "skor": 1-10, "catatan": "apa yang harus diperbaiki (kosongkan jika lolos)"}}
Beri lolos=true hanya jika skor >= 7 dan tidak ada masalah keamanan."""
    hasil = tanya_gemini(perintah, suhu=0.2)
    log(f"  Skor: {hasil.get('skor')} | Lolos: {hasil.get('lolos')} | {hasil.get('catatan', '')}")
    return hasil


# ---------------------------------------------------------------- Karyawan 4
GAYA_GAMBAR_CADANGAN = (
    "cute minimalist stick figure doodle, black outline drawing, simple flat 2D cartoon, "
    "plain light background, no text"
)
if NICHE == "horor":
    GAYA_GAMBAR_CADANGAN = (
        "cute minimalist stick figure doodle, black outline drawing, spooky mood, red accents, "
        "plain light background, no gore, no text"
    )
if GAYA_VISUAL == "sinematik":
    GAYA_GAMBAR_CADANGAN = (
        "colorful 2D anime illustration, dramatic lighting, detailed background, no text"
    )
if GAYA_VISUAL == "ilustrasi":
    GAYA_GAMBAR_CADANGAN = (
        "warm hand-drawn storybook illustration, soft colors, simple clean outlines, no text"
    )
if GAYA_VISUAL == "miniatur":
    GAYA_GAMBAR_CADANGAN = (
        "miniature diorama with small clay figurines, tilt-shift, soft lighting, colorful, no text"
    )


def _minta_gambar(prompt, path, gaya=None):
    """Satu permintaan ke Cloudflare. Mengembalikan 'ok', 'tolak' (dianggap tidak aman) atau 'gagal'."""
    url = f"https://api.cloudflare.com/client/v4/accounts/{CF_ACCOUNT}/ai/run/{MODEL_GAMBAR}"
    gaya = GAYA_GAMBAR if gaya is None else gaya
    teks = f"{prompt}. Style: {gaya}" if gaya else prompt
    if LAYAR_PENUH:
        teks = KOMPOSISI + teks
    body = {"prompt": teks[:2000], "steps": 4}
    try:
        r = requests.post(url, headers={"Authorization": f"Bearer {CF_TOKEN}"}, json=body, timeout=120)
    except requests.RequestException as e:
        log(f"  Koneksi Cloudflare gagal: {e}")
        return "gagal"
    if r.status_code == 200:
        if r.headers.get("content-type", "").startswith("image/"):
            data = r.content
        else:
            data = base64.b64decode(r.json().get("result", {})["image"])
        with open(path, "wb") as f:
            f.write(data)
        return "ok"
    if r.status_code == 429 and "daily free allocation" in r.text:
        return "kuota"
    if r.status_code in (401, 403):
        sys.exit("[GAGAL] Token/Account ID Cloudflare salah, atau kuota gratis habis hari ini.")
    if "NSFW" in r.text or "3030" in r.text or "8007" in r.text:
        log(f"  Ditolak filter: {r.text[:160]}")
        return "tolak"
    log(f"  Cloudflare error {r.status_code}: {r.text[:200]}")
    return "gagal"


def gambar_cadangan(path):
    """Kalau semua usaha gagal: gambar polos lembut, supaya video tetap jadi."""
    img = Image.new("RGB", (1024, 1024), (250, 240, 225))
    d = ImageDraw.Draw(img)
    d.ellipse([462, 300, 562, 400], outline=(0, 0, 0), width=10)          # kepala
    d.line([512, 400, 512, 620], fill=(0, 0, 0), width=10)                # badan
    d.line([512, 460, 420, 560], fill=(0, 0, 0), width=10)                # tangan
    d.line([512, 460, 604, 560], fill=(0, 0, 0), width=10)
    d.line([512, 620, 440, 760], fill=(0, 0, 0), width=10)                # kaki
    d.line([512, 620, 584, 760], fill=(0, 0, 0), width=10)
    img.save(path)


GAMBAR_CADANGAN_DIPAKAI = 0


def karyawan_ilustrator(prompt, path):
    global GAMBAR_CADANGAN_DIPAKAI
    aman = ("a simple stickman standing in a cozy Indonesian home, thoughtful and emotional mood, "
            "family drama scene")
    if NICHE == "horor":
        aman = ("a scared stickman looking at a half-open door with a shadow figure behind it, "
                "spooky mood")
    if GAYA_VISUAL == "sinematik":
        aman = ("a cinematic anime illustration of a person looking at a misty Indonesian landscape, dramatic light"
                if NICHE == "drama" else
                "a cinematic anime illustration of a misty jungle at night under a full moon, mysterious glow")
    if GAYA_VISUAL == "ilustrasi":
        aman = ("a cozy illustrated Indonesian living room with a thoughtful person, warm light"
                if NICHE == "drama" else
                "an illustrated dim hallway with a half-open door and a scared person, spooky mood")
    if GAYA_VISUAL == "miniatur":
        aman = ("a small clay figurine standing in a cozy miniature room, thoughtful mood"
                if NICHE == "drama" else
                "a scared small clay figurine looking at a half-open door in a miniature hallway, spooky mood")
    percobaan = [
        (prompt, GAYA_GAMBAR, "gaya utama"),
        (prompt, GAYA_GAMBAR_CADANGAN, "gaya cadangan"),
        (aman, GAYA_GAMBAR_CADANGAN, "adegan umum"),
    ]
    for p, gaya, label in percobaan:
        hasil = _minta_gambar(p, path, gaya)
        if hasil == "ok":
            if label != "gaya utama":
                log(f"  (gambar dibuat dengan {label})")
            return
        if hasil == "kuota":
            sys.exit("[BERHENTI] Jatah gambar gratis Cloudflare hari ini sudah habis "
                     "(pulih tiap jam 07.00 WIB). Tidak ada yang diposting.")
        if hasil == "gagal":
            time.sleep(5)
    GAMBAR_CADANGAN_DIPAKAI += 1
    log("  [PERINGATAN] Semua percobaan gambar gagal, memakai gambar stickman cadangan.")
    gambar_cadangan(path)


# ---------------------------------------------------------------- Karyawan 5
# Arahan gaya baca. Bawaan: KOSONG, karena model TTS Gemini terbaru sering ikut
# membacakan arahan. Karakter suara cukup diatur lewat SUARA_GEMINI.
# Variabel GAYA_SUARA sengaja DIABAIKAN: arahan apa pun bisa ikut dibacakan narator.
GAYA_BACA = ""


def perkiraan_detik(teks):
    """Perkiraan lama narasi dibaca pelan: sekitar 2,2 kata per detik."""
    return len(teks.split()) / 2.2


def tts_gemini(teks, path_wav):
    """Suara ekspresif dari Gemini TTS (gratis, kuota harian terbatas). True jika berhasil."""
    # percobaan 1: dengan arahan gaya; percobaan 2: teks polos (kalau arahan ikut terbaca)
    pilihan = (True, False) if GAYA_BACA else (False,)
    for pakai_gaya in pilihan:
        hasil = _tts_gemini_sekali(teks, path_wav, pakai_gaya)
        if hasil == "ok":
            return True
        if hasil != "kepanjangan":
            return False
    return False


def tts_gemini_polos(teks, path_wav):
    return _tts_gemini_sekali(teks, path_wav, False) == "ok"


def _tts_gemini_sekali(teks, path_wav, pakai_gaya):
    isi = f"{GAYA_BACA}\n{teks}" if pakai_gaya else teks
    for model in MODEL_SUARA:
        url = (
            "https://generativelanguage.googleapis.com/v1beta/models/"
            f"{model}:generateContent"
        )
        body = {
            "contents": [{"parts": [{"text": isi}]}],
            "generationConfig": {
                "responseModalities": ["AUDIO"],
                "speechConfig": {
                    "voiceConfig": {"prebuiltVoiceConfig": {"voiceName": SUARA_GEMINI}}
                },
            },
        }
        for percobaan in range(2):
            try:
                r = requests.post(url, json=body, headers=KEPALA_GEMINI, timeout=300)
            except requests.RequestException as e:
                log(f"  Gemini TTS koneksi gagal: {e}")
                time.sleep(5)
                continue
            if r.status_code == 200:
                try:
                    bagian = r.json()["candidates"][0]["content"]["parts"][0]["inlineData"]
                except (KeyError, IndexError):
                    log(f"  Gemini TTS ({model}) tidak mengirim audio.")
                    break
                pcm = base64.b64decode(bagian["data"])
                rate = 24000
                cocok = re.search(r"rate=(\d+)", bagian.get("mimeType", ""))
                if cocok:
                    rate = int(cocok.group(1))
                mentah = path_wav + ".pcm"
                with open(mentah, "wb") as f:
                    f.write(pcm)
                subprocess.run(
                    ["ffmpeg", "-y", "-loglevel", "error", "-f", "s16le", "-ar", str(rate),
                     "-ac", "1", "-i", mentah, path_wav],
                    check=True,
                )
                os.remove(mentah)
                lama = durasi(path_wav)
                batas_atas = perkiraan_detik(teks) * 1.25 + 3
                if lama > batas_atas:
                    log(f"  Audio {lama:.0f} dtk, terlalu panjang (maks {batas_atas:.0f}): "
                        "kemungkinan arahan ikut terbaca. Ulangi tanpa arahan gaya.")
                    return "kepanjangan"
                if lama > 10:
                    log(f"  Suara dari Gemini TTS ({model}, suara {SUARA_GEMINI}).")
                    return "ok"
                log("  Audio Gemini terlalu pendek, coba lagi...")
                continue
            if r.status_code == 429:
                log(f"  Kuota Gemini TTS ({model}) habis/sibuk.")
                break
            if r.status_code in (500, 503):
                time.sleep(15)
                continue
            log(f"  Gemini TTS ({model}) tidak tersedia: {r.status_code}")
            break
    return "gagal"


async def _tts_edge(teks, path):
    import edge_tts

    await edge_tts.Communicate(teks, SUARA, rate="-6%", pitch="-2Hz").save(path)


def tts_edge(teks, path_wav):
    mp3 = path_wav.replace(".wav", "_edge.mp3")
    for percobaan in range(3):
        try:
            asyncio.run(_tts_edge(teks, mp3))
            if os.path.getsize(mp3) > 1000:
                subprocess.run(
                    ["ffmpeg", "-y", "-loglevel", "error", "-i", mp3, "-ar", "24000",
                     "-ac", "1", path_wav],
                    check=True,
                )
                log(f"  Suara dari edge-tts ({SUARA}).")
                return True
        except Exception as e:  # noqa: BLE001
            log(f"  edge-tts gagal ({e}), coba lagi...")
            time.sleep(4)
    return False


def rapikan_suara(path_wav, jumlah_kata):
    """Buang bunyi aneh di ujung rekaman, perlambat kalau terlalu cepat, beri fade-out halus."""
    import wave

    import numpy as np

    with wave.open(path_wav) as w:
        sr = w.getframerate()
        x = np.frombuffer(w.readframes(w.getnframes()), np.int16).astype(np.float32) / 32768
    langkah = int(sr * 0.02)
    n = len(x) // langkah
    if n < 10:
        return
    rms = np.sqrt((x[: n * langkah].reshape(n, langkah) ** 2).mean(axis=1))
    bunyi = rms > max(0.01, rms.max() * 0.03)
    # tutup celah sunyi yang sangat pendek (<= 60 ms) supaya satu bunyi tidak terpecah
    i = 0
    while i < n:
        if not bunyi[i]:
            j = i
            while j < n and not bunyi[j]:
                j += 1
            if 0 < i and j < n and j - i <= 3:
                bunyi[i:j] = True
            i = j
        else:
            i += 1

    # potong sunyi di awal
    awal = int(np.argmax(bunyi))
    awal = max(awal - 5, 0)
    # buang "bunyi pendek" di ujung yang terpisah oleh jeda (artefak TTS), maksimal 2 kali
    akhir = n
    for _ in range(2):
        idx = np.where(bunyi[:akhir])[0]
        if len(idx) == 0:
            break
        ujung = idx[-1] + 1
        mulai_ekor = ujung
        while mulai_ekor > 0 and bunyi[mulai_ekor - 1]:
            mulai_ekor -= 1
        panjang_ekor = (ujung - mulai_ekor) * 0.02
        jeda = 0
        j = mulai_ekor - 1
        while j >= 0 and not bunyi[j]:
            jeda += 1
            j -= 1
        ekor_keras = rms[mulai_ekor:ujung].mean() > 2.5 * np.median(rms[:ujung][bunyi[:ujung]])
        if (panjang_ekor < 0.3 and jeda * 0.02 >= 0.15 and j > 0
                and (ekor_keras or panjang_ekor < 0.12)):
            log(f"  Membuang bunyi aneh {panjang_ekor:.2f} dtk di ujung rekaman.")
            akhir = j + 1
        else:
            akhir = ujung
            break
    akhir = min(akhir + 8, n)
    potong = x[awal * langkah: akhir * langkah]
    lama = len(potong) / sr

    # terlalu cepat? (narasi enak didengar sekitar 2,4-2,7 kata per detik)
    kecepatan = jumlah_kata / max(lama, 1)
    tempo = 1.0
    if kecepatan > 2.9:
        tempo = max(2.6 / kecepatan, 0.8)
        log(f"  Narasi terlalu cepat ({kecepatan:.1f} kata/dtk), diperlambat ke {tempo:.2f}x.")

    sementara = path_wav + ".tmp.wav"
    with wave.open(sementara, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes((np.clip(potong, -1, 1) * 32767).astype(np.int16).tobytes())
    lama_baru = lama / tempo
    filt = []
    if tempo != 1.0:
        filt.append(f"atempo={tempo:.3f}")
    filt.append(f"afade=t=out:st={max(lama_baru - 0.25, 0):.2f}:d=0.25")
    subprocess.run(
        ["ffmpeg", "-y", "-loglevel", "error", "-i", sementara, "-af", ",".join(filt),
         "-ar", str(sr), "-ac", "1", path_wav],
        check=True,
    )
    os.remove(sementara)


def karyawan_narator(teks, path_wav):
    """Membacakan SELURUH kisah sekaligus supaya intonasinya mengalir alami."""
    log("  Narator: membacakan kisah...")
    jadi = MESIN_SUARA in ("auto", "gemini") and tts_gemini(teks, path_wav)
    if not jadi:
        if MESIN_SUARA == "gemini":
            log("  Gemini TTS gagal, pakai cadangan edge-tts.")
        jadi = tts_edge(teks, path_wav)
    if not jadi:
        sys.exit("[GAGAL] Suara narasi tidak berhasil dibuat.")
    try:
        rapikan_suara(path_wav, len(teks.split()))
    except Exception as e:  # noqa: BLE001
        log(f"  (merapikan suara dilewati: {e})")


# ---------------------------------------------------------------- Karyawan 6
def cari_font(tebal=True):
    pola = ["*Bold.ttf", "*-Bold.ttf"] if tebal else ["*Regular.ttf", "DejaVuSans.ttf"]
    for p in pola:
        for folder in ("/usr/share/fonts", "/usr/local/share/fonts"):
            hasil = sorted(glob.glob(f"{folder}/**/{p}", recursive=True))
            dejavu = [h for h in hasil if "DejaVuSans" in h or "Liberation" in h]
            if dejavu:
                return dejavu[0]
            if hasil:
                return hasil[0]
    return None


FONT_TEBAL = cari_font(True)


def font(ukuran):
    if FONT_TEBAL:
        return ImageFont.truetype(FONT_TEBAL, ukuran)
    return ImageFont.load_default(size=ukuran)


def durasi(path):
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "default=nw=1:nk=1", path],
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    return float(out)


def tulis_tengah(draw, teks, y, fnt, lebar_maks_karakter, warna, bayangan=True, jarak=1.25):
    baris = textwrap.wrap(teks, width=lebar_maks_karakter)
    tinggi = int(fnt.size * jarak)
    for b in baris:
        lebar = draw.textlength(b, font=fnt)
        x = (W - lebar) / 2
        if bayangan:
            draw.text((x + 3, y + 3), b, font=fnt, fill=(0, 0, 0))
        draw.text((x, y), b, font=fnt, fill=warna)
        y += tinggi
    return y


def buat_latar(judul, warna, path):
    """Latar 1080x1920: judul di atas, bingkai gambar di tengah. Subtitle ditempel belakangan."""
    img = Image.new("RGB", (W, H), warna)
    d = ImageDraw.Draw(img)
    tulis_tengah(d, judul.upper(), 165, font(52), 30, (255, 230, 150))
    x0 = (W - UKURAN_GAMBAR) // 2
    y0 = 330
    d.rounded_rectangle(
        [x0 - 8, y0 - 8, x0 + UKURAN_GAMBAR + 8, y0 + UKURAN_GAMBAR + 8],
        radius=24, fill=(255, 255, 255),
    )
    if NAMA_PAGE:
        tulis_tengah(d, NAMA_PAGE, H - 110, font(34), 40, (220, 220, 220), bayangan=False)
    file_logo = cari_logo()
    if file_logo:
        # logo di tengah bagian atas, di atas "pil" krem supaya tetap terbaca di latar gelap
        logo = Image.open(file_logo).convert("RGBA")
        if logo.getbbox():
            logo = logo.crop(logo.getbbox())
        lebar_logo = 250
        logo = logo.resize((lebar_logo, round(logo.height * lebar_logo / logo.width)), Image.LANCZOS)
        pad = 14
        lapisan = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        dl = ImageDraw.Draw(lapisan)
        x, y = (W - (logo.width + pad * 2)) // 2, 30  # tengah bagian atas
        dl.rounded_rectangle([x, y, x + logo.width + pad * 2, y + logo.height + pad * 2],
                             radius=22, fill=(247, 240, 228, 225))
        lapisan.alpha_composite(logo, (x + pad, y + pad))
        img = Image.alpha_composite(img.convert("RGBA"), lapisan).convert("RGB")
    if WATERMARK:
        # watermark teks semi-transparan di sudut kanan atas
        lapisan = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        dl = ImageDraw.Draw(lapisan)
        fw = font(32)
        lebar = dl.textlength(WATERMARK, font=fw)
        x, y = W - 40 - lebar, 40
        dl.text((x + 2, y + 2), WATERMARK, font=fw, fill=(0, 0, 0, 110))
        dl.text((x, y), WATERMARK, font=fw, fill=(255, 255, 255, 170))
        img = Image.alpha_composite(img.convert("RGBA"), lapisan).convert("RGB")
    img.save(path)
    return x0, y0


EPISODE = 0
LABEL_NICHE = {"drama": "KISAH KELUARGA", "horor": "KISAH MISTERI"}


def buat_lapisan(judul, path):
    """Lapisan transparan untuk tata letak layar penuh: gradasi gelap atas & bawah, logo,
    label kategori + judul di kiri atas (gaya video referensi)."""
    lap = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    # gradasi supaya teks terbaca di atas gambar apa pun
    grad = Image.new("L", (1, H))
    for y in range(H):
        if y < 420:
            a = int(150 * (1 - y / 420))
        elif y > H - 620:
            a = int(170 * (y - (H - 620)) / 620)
        else:
            a = 0
        grad.putpixel((0, y), a)
    hitam = Image.new("RGBA", (W, H), (0, 0, 0, 255))
    hitam.putalpha(grad.resize((W, H)))
    lap.alpha_composite(hitam)
    d = ImageDraw.Draw(lap)
    y = 40
    file_logo = cari_logo()
    if file_logo:
        logo = Image.open(file_logo).convert("RGBA")
        if logo.getbbox():
            logo = logo.crop(logo.getbbox())
        lebar_logo = 210
        logo = logo.resize((lebar_logo, round(logo.height * lebar_logo / logo.width)), Image.LANCZOS)
        pad = 12
        x = (W - (logo.width + pad * 2)) // 2
        d.rounded_rectangle([x, y, x + logo.width + pad * 2, y + logo.height + pad * 2],
                            radius=20, fill=(247, 240, 228, 230))
        lap.alpha_composite(logo, (x + pad, y + pad))
        y += logo.height + pad * 2 + 26
    else:
        y = 70
    # label kategori (pil biru) + nomor episode
    label = LABEL_NICHE.get(NICHE, "KISAH") + (f" #{EPISODE:02d}" if EPISODE else "")
    fl = font(28)
    lw = d.textlength(label, font=fl)
    d.rounded_rectangle([48, y, 48 + lw + 32, y + 46], radius=10, fill=(30, 190, 230, 255))
    d.text((48 + 16, y + 23), label, font=fl, fill=(8, 20, 32), anchor="lm")
    y += 62
    # judul dalam kotak gelap, rata kiri
    fj = font(50)
    baris = textwrap.wrap(judul, width=26)[:3]
    tinggi = int(fj.size * 1.22)
    lebar_maks = max(d.textlength(b, font=fj) for b in baris) if baris else 0
    d.rounded_rectangle([40, y - 10, 40 + lebar_maks + 36, y + tinggi * len(baris) + 14],
                        radius=14, fill=(10, 12, 18, 215))
    for b in baris:
        d.text((58, y), b, font=fj, fill=(255, 255, 255))
        y += tinggi
    if NAMA_PAGE:
        tulis_tengah(d, NAMA_PAGE, H - 80, font(30), 40, (225, 225, 225), bayangan=False)
    lap.save(path)


def rakit_klip_penuh(lapisan, gambar, frame, out, arah):
    """Gambar memenuhi layar 9:16 dan bergeser pelan (kiri->kanan atau sebaliknya) + lapisan teks."""
    awal, akhir = (0.2, 0.8) if arah else (0.8, 0.2)
    filt = (
        f"[0:v]scale={H}:{H},"
        f"crop={W}:{H}:x='(iw-ow)*({awal}+({akhir}-{awal})*n/{max(frame, 1)})':y=0[g];"
        f"[g][1:v]overlay=0:0,format=yuv420p[v]"
    )
    subprocess.run(
        ["ffmpeg", "-y", "-loglevel", "error",
         "-loop", "1", "-framerate", str(FPS), "-i", gambar,
         "-loop", "1", "-framerate", str(FPS), "-i", lapisan,
         "-filter_complex", filt, "-map", "[v]",
         "-frames:v", str(frame),
         "-c:v", "libx264", "-preset", "veryfast", "-crf", "22", "-r", str(FPS),
         out],
        check=True,
    )


def pecah_kalimat(teks):
    bagian = re.split(r"(?<=[.!?])\s+", teks.strip())
    hasil = []
    for b in bagian:
        b = b.strip()
        if not b:
            continue
        # kalimat sangat panjang dipecah lagi di koma
        if len(b) > 110 and "," in b:
            potong = [p.strip() for p in b.split(",") if p.strip()]
            gabung = ""
            for p in potong:
                if len(gabung) + len(p) < 90:
                    gabung = f"{gabung}, {p}" if gabung else p
                else:
                    hasil.append(gabung + ",")
                    gabung = p
            if gabung:
                hasil.append(gabung)
        else:
            hasil.append(b)
    return hasil


def rakit_klip(latar, gambar, frame, pos, out):
    """Satu klip tanpa suara: latar + gambar yang pelan-pelan zoom, panjang = frame."""
    x0, y0 = pos
    s = UKURAN_GAMBAR
    filt = (
        f"[1:v]scale={s * 2}:{s * 2},"
        f"zoompan=z='min(zoom+0.0007,1.15)':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)'"
        f":d={frame}:s={s}x{s}:fps={FPS}[z];"
        f"[0:v][z]overlay={x0}:{y0},format=yuv420p[v]"
    )
    subprocess.run(
        ["ffmpeg", "-y", "-loglevel", "error",
         "-loop", "1", "-framerate", str(FPS), "-i", latar,
         "-i", gambar,
         "-filter_complex", filt, "-map", "[v]",
         "-frames:v", str(frame),
         "-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-r", str(FPS),
         out],
        check=True,
    )


def bobot(kata):
    """Perkiraan lama sebuah kata dibacakan: jumlah huruf + jeda tanda baca."""
    jeda = 0
    if kata.endswith(","):
        jeda = 5
    elif kata[-1:] in ".!?":
        jeda = 10
    return len(kata) + 3 + jeda


def normal(kata):
    return re.sub(r"[^a-z0-9]", "", kata.lower())


_model_whisper = None


def dengarkan(suara):
    """Transkrip narasi dengan faster-whisper: list (kata_normal, mulai, selesai, kata_asli)."""
    global _model_whisper
    try:
        from faster_whisper import WhisperModel
    except ImportError:
        log("  faster-whisper tidak terpasang, waktu subtitle pakai perkiraan.")
        return None
    try:
        if _model_whisper is None:
            log(f"  Memuat pendengar suara (whisper {MODEL_WHISPER})...")
            _model_whisper = WhisperModel(MODEL_WHISPER, device="cpu", compute_type="int8")
        # audio dibaca sendiri (tanpa PyAV) supaya tidak bentrok versi pustaka
        import wave

        import numpy as np

        sementara = suara + ".16k.wav"
        subprocess.run(
            ["ffmpeg", "-y", "-loglevel", "error", "-i", suara, "-ar", "16000", "-ac", "1",
             "-c:a", "pcm_s16le", sementara],
            check=True,
        )
        with wave.open(sementara) as w:
            audio = np.frombuffer(w.readframes(w.getnframes()), np.int16).astype(np.float32) / 32768
        os.remove(sementara)
        segmen, _ = _model_whisper.transcribe(
            audio, language="id", word_timestamps=True, beam_size=1
        )
        hasil = [(normal(w.word), w.start, w.end, w.word.strip())
                 for s in segmen for w in (s.words or [])]
    except Exception as e:  # noqa: BLE001
        log(f"  Whisper gagal ({e}), waktu subtitle pakai perkiraan.")
        return None
    return [h for h in hasil if h[0]]


def selaraskan(kata_naskah, dengar):
    """Cocokkan kata naskah dengan kata yang terdengar.
    Mengembalikan (waktu_mulai_per_kata, laporan)."""
    a = [normal(k) for k in kata_naskah]
    b = [h[0] for h in dengar]
    waktu = [None] * len(a)
    cocok_b = []
    for blok in difflib.SequenceMatcher(a=a, b=b, autojunk=False).get_matching_blocks():
        for n in range(blok.size):
            waktu[blok.a + n] = dengar[blok.b + n][1]
            cocok_b.append(blok.b + n)
    laporan = {"cocok": len(cocok_b), "total": len(a)}
    if cocok_b:
        pertama, terakhir = min(cocok_b), max(cocok_b)
        laporan["ekstra_awal"] = pertama
        laporan["ekstra_akhir"] = len(b) - 1 - terakhir
        laporan["potong_awal"] = dengar[pertama][1]
        laporan["potong_akhir"] = dengar[terakhir][2]
        # rangkaian kata asing terpanjang di tengah narasi
        terpakai = set(cocok_b)
        terpanjang, kini = 0, 0
        for x in range(pertama, terakhir + 1):
            kini = 0 if x in terpakai else kini + 1
            terpanjang = max(terpanjang, kini)
        laporan["ekstra_tengah"] = terpanjang
        laporan["teks_awal"] = " ".join(h[3] for h in dengar[:pertama])
        laporan["teks_akhir"] = " ".join(h[3] for h in dengar[terakhir + 1:])
    return waktu, laporan


def potong_audio(path, mulai, selesai):
    sementara = path + ".potong.wav"
    subprocess.run(
        ["ffmpeg", "-y", "-loglevel", "error", "-i", path,
         "-ss", f"{max(mulai, 0):.3f}", "-to", f"{selesai:.3f}",
         "-af", "afade=t=in:d=0.05", sementara],
        check=True,
    )
    os.replace(sementara, path)


def periksa_dan_selaraskan(kata, teks_narasi, suara):
    """Dengarkan ulang narasi: buang kalimat yang tidak ada di naskah (mis. arahan yang ikut
    terbaca) lalu kembalikan waktu mulai tiap kata. None = pakai perkiraan."""
    for putaran in range(3):
        dengar = dengarkan(suara)
        if not dengar or len(dengar) < len(kata) * 0.5:
            if dengar is not None:
                log("  Whisper hanya menangkap sedikit kata, waktu subtitle pakai perkiraan.")
            return None
        waktu, lap = selaraskan(kata, dengar)
        log("  Terdengar di awal: \"" + " ".join(h[3] for h in dengar[:12]) + " ...\"")
        log("  Terdengar di akhir: \"... " + " ".join(h[3] for h in dengar[-10:]) + "\"")
        log(f"  {lap['cocok']}/{lap['total']} kata cocok dengan suara.")
        if lap["cocok"] < lap["total"] * 0.4:
            return None
        if lap["ekstra_tengah"] >= 6 and putaran == 0:
            log(f"  Ada {lap['ekstra_tengah']} kata asing di tengah narasi. "
                "Suara dibuat ulang tanpa arahan gaya.")
            if tts_gemini_polos(teks_narasi, suara) or tts_edge(teks_narasi, suara):
                rapikan_suara(suara, len(kata))
                continue
        # Ucapan asing hanya dibuang kalau kata pertama/terakhir naskah memang sudah terdengar.
        # Kalau tidak, bisa jadi whisper cuma salah dengar kata naskah itu sendiri.
        if all(w is None for w in waktu[:2]):
            lap["ekstra_awal"] = 0
        if all(w is None for w in waktu[-2:]):
            lap["ekstra_akhir"] = 0
        # Akhir cerita tidak terdengar sama sekali? Mesin suara mungkin memotong narasi.
        hilang_akhir = all(w is None for w in waktu[-4:]) and lap["ekstra_akhir"] == 0
        if hilang_akhir and putaran < 2:
            log("  Kalimat terakhir naskah tidak terdengar: narasi kemungkinan terpotong. "
                "Suara dibuat ulang.")
            if tts_gemini_polos(teks_narasi, suara) or tts_edge(teks_narasi, suara):
                rapikan_suara(suara, len(kata))
                continue
        if lap["ekstra_awal"] >= 2 or lap["ekstra_akhir"] >= 2:
            if lap["ekstra_awal"] >= 2:
                log(f"  Membuang ucapan di luar naskah (awal): \"{lap['teks_awal'][:120]}\"")
            if lap["ekstra_akhir"] >= 2:
                log(f"  Membuang ucapan di luar naskah (akhir): \"{lap['teks_akhir'][:120]}\"")
            awal = lap["potong_awal"] - 0.15 if lap["ekstra_awal"] >= 2 else 0
            akhir = lap["potong_akhir"] + 0.35 if lap["ekstra_akhir"] >= 2 else durasi(suara)
            potong_audio(suara, awal, akhir)
            continue  # dengarkan lagi supaya waktunya tepat
        return waktu
    return None


def isi_waktu_kosong(kata, waktu, total):
    """Kata yang tidak tertangkap whisper diberi waktu di antara tetangganya (sesuai panjang kata)."""
    n = len(kata)
    waktu = list(waktu)
    if waktu[0] is None:
        waktu[0] = 0.0
    i = 0
    while i < n:
        if waktu[i] is not None:
            i += 1
            continue
        mulai = i
        while i < n and waktu[i] is None:
            i += 1
        kiri = waktu[mulai - 1]
        kanan = waktu[i] if i < n else total - 0.5
        b = [bobot(k) for k in kata[mulai - 1:i]]
        jumlah = sum(b)
        t = kiri
        for j, idx in enumerate(range(mulai, i)):
            t += (kanan - kiri) * b[j] / jumlah
            waktu[idx] = t
    # pastikan selalu maju
    for i in range(1, n):
        if waktu[i] <= waktu[i - 1]:
            waktu[i] = waktu[i - 1] + 0.05
    return waktu


def waktu_kata_perkiraan(kata, total):
    b = [bobot(k) for k in kata]
    jumlah = sum(b)
    waktu, t = [], 0.0
    for x in b:
        waktu.append(t)
        t += total * x / jumlah
    return waktu


def ass_waktu(detik):
    detik = max(detik, 0)
    j = int(detik // 3600)
    m = int(detik % 3600 // 60)
    d = detik % 60
    return f"{j}:{m:02d}:{d:05.2f}"


def kelompok_kata(kata):
    """Bagi kata jadi potongan pendek (maks 4 kata / 24 huruf), putus di tanda baca."""
    grup, kini = [], []
    for i, k in enumerate(kata):
        calon = " ".join(kata[x] for x in kini + [i])
        if kini and (len(kini) >= 4 or len(calon) > 24):
            grup.append(kini)
            kini = []
        kini.append(i)
        if k[-1:] in ".,!?;:":
            grup.append(kini)
            kini = []
    if kini:
        grup.append(kini)
    return grup


def buat_subtitle_ass(kata, mulai, total, path, hook=""):
    """Subtitle 'karaoke': potongan kalimat pendek tampil tenang,
    kata yang sedang diucapkan menyala kuning."""
    nama_font = "DejaVu Sans"
    if FONT_TEBAL and "Liberation" in FONT_TEBAL:
        nama_font = "Liberation Sans"
    if GAYA_VISUAL == "sinematik":
        # teks kuning bergaris hitam di tengah-bawah, tanpa kotak (seperti video legenda referensi)
        gaya_sub = (f"Style: Sub,{nama_font},64,&H0000E1FF,&H0000E1FF,&H00000000,&H96000000,"
                    "-1,0,0,0,100,100,1,0,1,6,2,2,80,80,560,1")
    elif LAYAR_PENUH:
        # kotak gelap di bawah, kata yang diucapkan berwarna biru muda (seperti video referensi)
        gaya_sub = (f"Style: Sub,{nama_font},66,&H00FFFFFF,&H00FFFFFF,&H30120E0A,&H00000000,"
                    "-1,0,0,0,100,100,1,0,3,16,0,2,80,80,250,1")
    else:
        gaya_sub = (f"Style: Sub,{nama_font},86,&H00FFFFFF,&H00FFFFFF,&H00000000,&H64000000,"
                    "-1,0,0,0,100,100,1,0,1,7,3,8,70,70,1400,1")
    kepala = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {W}
PlayResY: {H}
WrapStyle: 0

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
{gaya_sub}
Style: Hook,{nama_font},94,&H0033D7FF,&H0033D7FF,&H00000000,&H96000000,-1,0,0,0,100,100,2,0,3,22,0,8,60,60,720,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    kuning = r"{\c&HE6BE1E&}" if LAYAR_PENUH else r"{\c&H33D7FF&}"
    if GAYA_VISUAL == "sinematik":
        kuning = r"{\c&HFFFFFF&}"  # kata yang diucapkan jadi putih di antara teks kuning
    putih = r"{\c&H00E1FF&}" if GAYA_VISUAL == "sinematik" else r"{\c&HFFFFFF&}"
    baris = []
    for grup in kelompok_kata(kata):
        akhir_grup = mulai[grup[-1] + 1] if grup[-1] + 1 < len(kata) else total
        akhir_grup = min(akhir_grup, mulai[grup[-1]] + 1.6)
        bersih = [re.sub(r"[{}\\]", "", kata[i]).upper() for i in grup]
        for n, i in enumerate(grup):
            awal = mulai[i]
            akhir = mulai[grup[n + 1]] if n + 1 < len(grup) else akhir_grup
            if akhir <= awal:
                continue
            potongan = []
            for m, teks in enumerate(bersih):
                potongan.append((kuning if m == n else putih) + teks)
            # efek muncul halus hanya saat potongan kalimat baru tampil
            masuk = r"{\fad(80,0)}" if n == 0 else ""
            baris.append(
                f"Dialogue: 0,{ass_waktu(awal)},{ass_waktu(akhir)},Sub,,0,0,0,,{masuk}" + " ".join(potongan)
            )
    # teks hook besar di 3 detik pertama: DIMATIKAN (mengganggu penonton).
    # Bisa dinyalakan lagi dengan variabel TAMPIL_HOOK=ya.
    if os.environ.get("TAMPIL_HOOK", "").strip().lower() not in ("ya", "1", "true", "on"):
        hook = ""
        kata = []
    hook = re.sub(r"[{}\\]", "", (hook or "").strip()).upper()
    if not hook and kata:
        hook = " ".join(kata[:6]).upper().rstrip(",.")
    if hook:
        baris.insert(0, "Dialogue: 1,0:00:00.00,0:00:02.80,Hook,,0,0,0,,"
                        r"{\fad(0,250)\fscx60\fscy60\t(0,160,\fscx106\fscy106)\t(160,260,\fscx100\fscy100)}"
                        + hook)
    with open(path, "w", encoding="utf-8") as f:
        f.write(kepala + "\n".join(baris) + "\n")


def karyawan_editor(naskah):
    log("\n[4-6] ILUSTRATOR + NARATOR + EDITOR: membuat video...")
    os.makedirs(FOLDER, exist_ok=True)

    # 1. susun daftar kata beserta nomor adegannya
    kata, adegan_kata = [], []
    for i, adegan in enumerate(naskah["adegan"], start=1):
        for k in adegan["narasi"].split():
            kata.append(k)
            adegan_kata.append(i)

    # 2. suara: seluruh kisah dibaca sekali jalan
    suara = f"{FOLDER}/narasi.wav"
    karyawan_narator(" ".join(kata), suara)
    lama_suara = durasi(suara)
    total = lama_suara + 0.8

    # 3. waktu tiap kata (didengarkan ulang, atau diperkirakan)
    waktu = periksa_dan_selaraskan(kata, " ".join(kata), suara)
    lama_suara = durasi(suara)  # bisa berubah kalau ada bagian yang dibuang
    total = lama_suara + 0.8
    if waktu:
        mulai = isi_waktu_kosong(kata, waktu, lama_suara)
    else:
        mulai = waktu_kata_perkiraan(kata, lama_suara)

    # 4. satu klip per adegan, panjangnya mengikuti kapan adegan berikutnya mulai dibacakan
    jumlah_adegan = len(naskah["adegan"])
    awal_adegan = {}
    for idx, a in enumerate(adegan_kata):
        awal_adegan.setdefault(a, mulai[idx])
    awal_adegan[1] = 0.0
    batas = [awal_adegan.get(a, 0.0) for a in range(1, jumlah_adegan + 1)] + [total]
    frame_batas = [round(t * FPS) for t in batas]

    klip = []
    for a in range(1, jumlah_adegan + 1):
        log(f"  Adegan {a}/{jumlah_adegan}: membuat gambar...")
        gambar = f"{FOLDER}/gambar_{a}.jpg"
        karyawan_ilustrator(naskah["adegan"][a - 1]["prompt_gambar"], gambar)
        warna = WARNA_LATAR[(a - 1) % len(WARNA_LATAR)]
        latar = f"{FOLDER}/latar_{a}.png"
        frame = max(frame_batas[a] - frame_batas[a - 1], 1)
        out = f"{FOLDER}/klip_{a:03d}.mp4"
        if LAYAR_PENUH:
            buat_lapisan(naskah["judul"], latar)
            rakit_klip_penuh(latar, gambar, frame, out, arah=(a % 2 == 1))
        else:
            pos = buat_latar(naskah["judul"], warna, latar)
            rakit_klip(latar, gambar, frame, pos, out)
        klip.append(out)

    # 5. sambung klip, tempel subtitle per kata + suara
    daftar = f"{FOLDER}/daftar.txt"
    with open(daftar, "w") as f:
        for k in klip:
            f.write(f"file '{os.path.basename(k)}'\n")
    gambar_saja = f"{FOLDER}/gambar_saja.mp4"
    subprocess.run(
        ["ffmpeg", "-y", "-loglevel", "error", "-f", "concat", "-safe", "0",
         "-i", daftar, "-c", "copy", gambar_saja],
        check=True,
    )
    sub = f"{FOLDER}/subtitle.ass"
    buat_subtitle_ass(kata, mulai, total, sub, naskah.get("hook_layar", ""))
    hasil = f"{FOLDER}/video_final.mp4"
    filter_sub = "subtitles=subtitle.ass"
    if FONT_TEBAL:
        filter_sub += f":fontsdir={os.path.dirname(FONT_TEBAL)}"
    subprocess.run(
        ["ffmpeg", "-y", "-loglevel", "error",
         "-i", os.path.basename(gambar_saja), "-i", os.path.basename(suara),
         "-filter_complex", f"[0:v]{filter_sub}[v];[1:a]apad=pad_dur=1[a]",
         "-map", "[v]", "-map", "[a]",
         "-c:v", "libx264", "-preset", "veryfast", "-crf", "22", "-pix_fmt", "yuv420p",
         "-c:a", "aac", "-ar", "44100", "-ac", "2", "-b:a", "160k",
         "-t", f"{durasi(gambar_saja):.2f}", "-movflags", "+faststart", os.path.basename(hasil)],
        check=True, cwd=FOLDER,
    )
    log(f"  Video jadi: {hasil} ({durasi(hasil):.1f} detik)")
    return hasil


# ---------------------------------------------------------------- Karyawan 7
def siapkan_token_page():
    """Pastikan token yang dipakai adalah token PAGE. Kalau yang tersimpan token akun pribadi,
    coba tukar otomatis menjadi token Page."""
    global FB_TOKEN
    r = requests.get("https://graph.facebook.com/me",
                     params={"fields": "id,name", "access_token": FB_TOKEN}, timeout=30)
    if r.status_code != 200:
        sys.exit(f"[GAGAL] Token Facebook tidak valid / kedaluwarsa: {r.text[:300]}")
    saya = r.json()
    if saya.get("id") == FB_PAGE_ID:
        log(f"  Token Page OK ({saya.get('name')}).")
        return
    log(f"  Token yang tersimpan adalah token akun '{saya.get('name')}', bukan token Page. "
        "Mencoba mengambil token Page otomatis...")
    r = requests.get(f"https://graph.facebook.com/{FB_PAGE_ID}",
                     params={"fields": "access_token,name", "access_token": FB_TOKEN}, timeout=30)
    token = r.json().get("access_token") if r.status_code == 200 else None
    if not token:
        sys.exit("[GAGAL] Tidak bisa mengambil token Page. Pastikan FB_PAGE_ID benar dan token dibuat "
                 "dengan izin pages_show_list, pages_read_engagement, pages_manage_posts. "
                 f"Detail: {r.text[:300]}")
    FB_TOKEN = token
    log(f"  Berhasil memakai token Page '{r.json().get('name')}'.")


def karyawan_pengunggah(video, caption):
    log("\n[7] PENGUNGGAH: memposting Reels ke Page Facebook...")
    siapkan_token_page()
    base = f"https://graph.facebook.com/{FB_PAGE_ID}/video_reels"
    r = requests.post(base, data={"upload_phase": "start", "access_token": FB_TOKEN}, timeout=60)
    if r.status_code != 200:
        sys.exit(f"[GAGAL] Facebook menolak (start): {r.text[:500]}")
    mulai = r.json()
    video_id = mulai["video_id"]
    upload_url = mulai.get("upload_url") or f"https://rupload.facebook.com/video-upload/v21.0/{video_id}"
    ukuran = os.path.getsize(video)
    with open(video, "rb") as f:
        r = requests.post(
            upload_url,
            headers={
                "Authorization": f"OAuth {FB_TOKEN}",
                "offset": "0",
                "file_size": str(ukuran),
            },
            data=f,
            timeout=600,
        )
    if r.status_code != 200:
        sys.exit(f"[GAGAL] Upload video ke Facebook gagal: {r.text[:500]}")
    r = requests.post(
        base,
        data={
            "upload_phase": "finish",
            "video_id": video_id,
            "video_state": "PUBLISHED",
            "description": caption,
            "access_token": FB_TOKEN,
        },
        timeout=60,
    )
    if r.status_code != 200 or not r.json().get("success", False):
        sys.exit(f"[GAGAL] Facebook menolak (finish): {r.text[:500]}")
    log(f"  Berhasil! ID video Reels: {video_id}")
    log("  Facebook masih memproses video beberapa menit sebelum muncul di Page.")
    return video_id


# ---------------------------------------------------------------- Bos
def main():
    log(f"=== PABRIK REELS mulai (mode: {MODE}, niche: {NICHE}, gaya: {GAYA_VISUAL}, target {DURASI} detik) ===")
    wajib("GEMINI_API_KEY", GEMINI_KEY)
    wajib("CF_ACCOUNT_ID", CF_ACCOUNT)
    wajib("CF_API_TOKEN", CF_TOKEN)
    if MODE == "posting":
        wajib("FB_PAGE_ID", FB_PAGE_ID)
        wajib("FB_PAGE_TOKEN", FB_TOKEN)

    file_logo = cari_logo()
    if file_logo:
        log(f"Watermark logo: {file_logo}")
    else:
        log("[PERINGATAN] File logo.png tidak ditemukan di gudang GitHub, video dibuat TANPA logo. "
            f"Isi folder: {', '.join(sorted(os.listdir('.')))}")
    riwayat = baca_riwayat()
    global EPISODE
    EPISODE = len(riwayat) + 1
    ide = karyawan_perencana(riwayat)

    dilarang = PEMBUKA_TERLARANG + [p for p in pembuka_terakhir(riwayat) if p not in PEMBUKA_TERLARANG]
    naskah, catatan = None, None
    for putaran in range(3):
        naskah = karyawan_penulis(ide, catatan, dilarang)
        qc = karyawan_pemeriksa(naskah)
        if qc.get("lolos"):
            break
        catatan = qc.get("catatan") or "perbaiki kualitas secara umum"
    else:
        sys.exit("[BERHENTI] Naskah tidak lolos QC setelah 3 kali revisi. Tidak ada yang diposting.")

    naskah["adegan"] = naskah["adegan"][:ADEGAN_MAKS + 1]
    video = karyawan_editor(naskah)

    hashtag = " ".join(naskah.get("hashtag", []))
    caption = (
        f"{naskah['caption']}\n\n"
        "📖 Cerita fiksi. Ilustrasi & suara dibuat dengan bantuan AI.\n\n"
        f"{hashtag} #kisahfiksi" + (" #ceritahoror" if NICHE == "horor" else "")
    )
    os.makedirs(FOLDER, exist_ok=True)
    with open(f"{FOLDER}/caption.txt", "w", encoding="utf-8") as f:
        f.write(caption)
    with open(f"{FOLDER}/naskah.json", "w", encoding="utf-8") as f:
        json.dump(naskah, f, ensure_ascii=False, indent=2)

    if MODE == "posting" and GAMBAR_CADANGAN_DIPAKAI:
        sys.exit(f"[BERHENTI] {GAMBAR_CADANGAN_DIPAKAI} gambar memakai stickman cadangan, "
                 "kualitas kurang bagus. Video TIDAK diposting supaya Page tetap rapi.")
    if MODE == "posting":
        video_id = karyawan_pengunggah(video, caption)
        riwayat.append({"judul": naskah["judul"], "video_id": video_id,
                        "waktu": time.strftime("%Y-%m-%d %H:%M"),
                        "tema": ide.get("_tema", ""),
                        "pembuka_caption": _awal(naskah.get("caption")),
                        "pembuka_narasi": _awal((naskah.get("adegan") or [{}])[0].get("narasi"))})
        with open(RIWAYAT, "w", encoding="utf-8") as f:
            json.dump(riwayat[-200:], f, ensure_ascii=False, indent=2)
    else:
        log("\nMODE UJI: video TIDAK diposting. Unduh hasilnya di bagian 'Artifacts'.")

    log("\n=== SELESAI ===")
    log(f"Judul  : {naskah['judul']}")
    log(f"Caption:\n{caption}")


if __name__ == "__main__":
    main()
