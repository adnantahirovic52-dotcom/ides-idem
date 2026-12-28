import json
import os
import random
import re
import sqlite3
import time
import uuid
from flask import Flask, jsonify, render_template, request
from google import genai
from google.genai import types

app = Flask(__name__)
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
IS_CLOUD = bool(os.environ.get("RENDER") or os.environ.get("PORT"))
DB_PATH = "/tmp/igra.db" if IS_CLOUD else os.path.join(BASE_DIR, "igra.db")

client = genai.Client(api_key=os.environ.get("GEMINI_API_KEY"))

PREFERRED_MODELS = [
    "gemini-3.5-flash-lite",
    "gemini-2.5-flash",
    "gemini-2.0-flash",
]


def resolve_model() -> str:
    env_model = (os.environ.get("GEMINI_MODEL") or "").strip().replace("models/", "")
    if env_model:
        return env_model
    try:
        available = []
        for m in client.models.list():
            name = (getattr(m, "name", "") or "").replace("models/", "")
            if name:
                available.append(name)
        print("DOSTUPNI MODELI:", available[:15])
        for pref in PREFERRED_MODELS:
            if pref in available:
                return pref
        for name in available:
            if "3.5" in name and "flash" in name:
                return name
        for name in available:
            if "gemini" in name and "flash" in name:
                return name
    except Exception as e:
        print("MODEL LIST ERR:", repr(e))
    return PREFERRED_MODELS[0]


MODEL = resolve_model()
print("KORISTIM GEMINI MODEL:", MODEL)

UKUPNO_PITANJA_SOLO = 10
PITANJA_PO_IGRACU_MP = 5

STANICE = [
    {"km": 0, "grad": "Tuzla", "lat": 44.5384, "lon": 18.6671},
    {"km": 65, "grad": "Doboj", "lat": 44.7318, "lon": 18.0867},
    {"km": 150, "grad": "Zenica", "lat": 44.2033, "lon": 17.9078},
    {"km": 220, "grad": "Sarajevo", "lat": 43.8563, "lon": 18.4131},
    {"km": 310, "grad": "Mostar", "lat": 43.3438, "lon": 17.8078},
    {"km": 400, "grad": "Neum", "lat": 42.9225, "lon": 17.6156},
    {"km": 520, "grad": "Dubrovnik", "lat": 42.6507, "lon": 18.0944},
    {"km": 660, "grad": "Split", "lat": 43.5081, "lon": 16.4402},
    {"km": 820, "grad": "Zagreb", "lat": 45.8150, "lon": 15.9819},
    {"km": 1000, "grad": "Beograd", "lat": 44.7866, "lon": 20.4489},
    {"km": 1250, "grad": "Beč", "lat": 48.2082, "lon": 16.3738},
]

TEME_POOL = [
    "Automobili i vozila",
    "Hrana i piće",
    "Fudbal i sport",
    "Geografija i gradovi",
    "Filmovi i serije",
    "Tehnologija i brendovi",
    "Životinje i priroda",
    "Istorija i događaji",
    "Video igre",
    "Moda i odjeća",
    "Nauka i svemir",
    "Putovanja i države",
    "Zanimanja i profesije",
    "Kućni predmeti i alati",
    "Poznate ličnosti",
    "Crtani filmovi i animacija",
]

ZADNJE_TEME = []

BESMISLICE = {
    "idk", "ne znam", "nez", "asdf", "qwerty", "test", "aaa", "bbb", "ccc",
    "nista", "ništa", "nema", "nzm", "wtf", "lol", "ok", "okej", "x", "xx", "xxx",
}

GEN_CFG = types.GenerateContentConfig(
    temperature=1.0,
    max_output_tokens=220,
    response_mime_type="application/json",
)

SOBE = {}


def init_db():
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS istorija (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            nick TEXT,
            pitanje TEXT,
            odgovor TEXT,
            km INTEGER,
            poeni INTEGER
        )
        """
    )
    cur.execute("PRAGMA table_info(istorija)")
    cols = {row[1] for row in cur.fetchall()}
    for col, col_type in [
        ("nick", "TEXT"),
        ("pitanje", "TEXT"),
        ("odgovor", "TEXT"),
        ("km", "INTEGER"),
        ("poeni", "INTEGER"),
    ]:
        if col not in cols:
            cur.execute(f"ALTER TABLE istorija ADD COLUMN {col} {col_type}")
    conn.commit()
    conn.close()


def izgleda_kao_besmislica(odgovor: str) -> bool:
    s = re.sub(r"\s+", " ", (odgovor or "").strip().lower())
    if len(s) < 2:
        return True
    if s in BESMISLICE:
        return True
    if re.fullmatch(r"[\d\W_]+", s):
        return True
    if re.fullmatch(r"(.)\1{2,}", s):
        return True
    bez_razmaka = re.sub(r"[^a-zčćžšđ]", "", s)
    if len(bez_razmaka) >= 5 and re.search(r"[bcdfghjklmnpqrstvwxzčćžšđ]{5,}", bez_razmaka):
        return True
    return False


def pozicija_na_ruti(km: int):
    km = max(0, km)
    for i in range(len(STANICE) - 1):
        a, b = STANICE[i], STANICE[i + 1]
        if a["km"] <= km <= b["km"]:
            ratio = (km - a["km"]) / max(1, (b["km"] - a["km"]))
            lat = a["lat"] + (b["lat"] - a["lat"]) * ratio
            lon = a["lon"] + (b["lon"] - a["lon"]) * ratio
            return lat, lon, a["grad"], b["grad"]
    z = STANICE[-1]
    extra = (km - z["km"]) * 0.002
    return z["lat"] + extra, z["lon"] + extra, z["grad"], "Dalje"


def gradovi_izmedju(stari_km: int, novi_km: int):
    if novi_km <= stari_km:
        return []
    putanja = []
    for s in STANICE:
        if stari_km < s["km"] <= novi_km:
            putanja.append({"grad": s["grad"], "km": s["km"], "lat": s["lat"], "lon": s["lon"]})
    return putanja


def ocisti_json(tekst: str) -> dict:
    tekst = (tekst or "").strip()
    if tekst.startswith("```"):
        lines = tekst.splitlines()
        lines = [l for l in lines if not l.strip().startswith("```")]
        tekst = "\n".join(lines).strip()
    start = tekst.find("{")
    end = tekst.rfind("}")
    if start != -1 and end != -1 and end > start:
        tekst = tekst[start : end + 1]
    return json.loads(tekst)


def call_gemini_json(prompt: str, config: types.GenerateContentConfig = GEN_CFG) -> dict:
    candidates = [MODEL] + [m for m in PREFERRED_MODELS if m != MODEL]
    last_err = None
    for model_name in candidates:
        for pokusaj in range(2):
            try:
                resp = client.models.generate_content(
                    model=model_name,
                    contents=prompt,
                    config=config,
                )
                return ocisti_json(resp.text)
            except Exception as e:
                last_err = e
                print(f"GEMINI ERR ({model_name}, try {pokusaj + 1}):", repr(e))
                time.sleep(0.35)
    raise RuntimeError(str(last_err))


def generisi_ai_pitanje(tezina: str, prethodna: list):
    tezina_pravilo = {
        "lako": "široka i svima poznata kategorija",
        "srednje": "konkretna popularna kategorija",
        "teško": "malo uža ali zanimljiva kategorija gdje se cijeni znanje",
    }.get(tezina, "konkretna popularna kategorija")

    dostupne_teme = [t for t in TEME_POOL if t not in ZADNJE_TEME[-5:]]
    odabrana_tema = random.choice(dostupne_teme or TEME_POOL)
    ZADNJE_TEME.append(odabrana_tema)

    prompt = (
        f"Generiši JEDNO potpuno novo kviz pitanje na bosanskom/srpskom jeziku za igru rijetkosti.\n"
        f"OBAVEZNA TEMA: {odabrana_tema}\n"
        f"Težina: {tezina_pravilo}\n\n"
        "PRAVILA:\n"
        "- Pitanje MORA počinjati sa 'Navedi ...' i imati mnogo mogućih tačnih odgovora.\n"
        "- STROGO ZABRANJENO: rok bendovi, muzički bendovi, pitanja 'na slovo B' ili ponavljanje sličnih šablona.\n"
        "- STROGO ZABRANJENO je davati primjere odgovora u 'pitanje' ili 'opis' (NE PIŠI 'npr. ...').\n"
        "- U polje 'opis' napiši samo kratku uputu od 3-5 riječi, npr. 'što rjeđi tačan odgovor'.\n"
        "- Zabranjeno: da/ne pitanja, definicije, A/B/C opcije.\n"
        f"- Nemoj ponavljati niti biti sličan ovim pitanjima: {prethodna[-15:]}\n"
        'Vrati ISKLJUČIVO JSON: {"tema":"...","pitanje":"...","opis":"..."}'
    )

    rez = call_gemini_json(prompt, GEN_CFG)
    pitanje = (rez.get("pitanje") or "").strip()
    if not pitanje:
        raise ValueError("AI nije vratio pitanje.")
    opis = (rez.get("opis") or "što rjeđi tačan odgovor").strip()
    if "npr" in opis.lower() or "," in opis:
        opis = "što rjeđi tačan odgovor"
    return {
        "tema": (rez.get("tema") or odabrana_tema).strip(),
        "pitanje": pitanje,
        "opis": opis,
    }


def ocijeni_odgovor(pitanje: str, odgovor: str, tezina: str):
    prompt = (
        f'Težina: "{tezina}"\n'
        f'Pitanje: "{pitanje}"\n'
        f'Odgovor igrača: "{odgovor}"\n\n'
        "1. Provjeri da li je odgovor stvarno TAČAN, realan pojam i pripada kategoriji.\n"
        "   - Nasumična slova, tastatura-lupanje, brojevi ili šale -> validno:false, blizu:false, prijedlog:null.\n"
        "   - Ako je mali tipfeler, pogrešan padež/oblik ili vrlo blizak pojam koji pripada kategoriji -> "
        "validno:false, blizu:true, prijedlog:'tačan naziv'.\n"
        "2. Ako je TAČNO, BUDI STROG kod procjene rijetkosti:\n"
        "   - 'vrlo_cest': Audi, BMW, Mercedes, VW, Suzuki, Toyota, Nike, Real Madrid, Barcelona, AC/DC, Metallica, Pariz, Rim, pica, ćevapi.\n"
        "   - 'srednje': Volvo, Mazda, Borussia Dortmund, Pearl Jam, Lisabon.\n"
        "   - 'rijedak': Saab, Lancia, Atalanta, Mastodon, Talin.\n"
        "   - 'vrlo_rijedak': Baš opskuran, nišni ili egzotičan tačan odgovor.\n\n"
        'Vrati ISKLJUČIVO JSON: {"validno":bool,"blizu":bool,"prijedlog":str|null,'
        '"rijetkost":"vrlo_cest"|"srednje"|"rijedak"|"vrlo_rijedak"|null}.'
    )
    eval_cfg = types.GenerateContentConfig(
        temperature=0.1,
        max_output_tokens=180,
        response_mime_type="application/json",
    )
    rez = call_gemini_json(prompt, eval_cfg)
    print("AI OCJENA:", odgovor, "->", rez)
    return rez


def provjeri_interni(nick, pitanje, odgovor, tezina, timeout, skip, ukupno_km, poeni):
    lat, lon, grad_a, grad_b = pozicija_na_ruti(ukupno_km)
    cist = re.sub(r"\s+", " ", (odgovor or "")).strip()

    if skip:
        return {
            "ok": False, "preskoceno": True, "nevezano": False, "blizu": False, "prijedlog": None,
            "rijetkost": "nista", "km": 0, "poeni_dodano": 0, "poeni": poeni,
            "ukupno_km": ukupno_km, "brzina": "stop", "prevoz": "Stop", "ikona": "⏭️",
            "lat": lat, "lon": lon, "dionica": f"{grad_a} → {grad_b}",
            "prolazni_gradovi": [],
            "poruka": "Pitanje preskočeno (0 poena)",
        }

    if timeout or not cist or izgleda_kao_besmislica(cist):
        return {
            "ok": False, "preskoceno": False, "nevezano": True, "blizu": False, "prijedlog": None,
            "rijetkost": "nista", "km": 0, "poeni_dodano": 0, "poeni": poeni,
            "ukupno_km": ukupno_km, "brzina": "stop", "prevoz": "Stop", "ikona": "🛑",
            "lat": lat, "lon": lon, "dionica": f"{grad_a} → {grad_b}",
            "prolazni_gradovi": [],
            "poruka": "Isteklo vrijeme ili nije validan odgovor (0 poena)" if timeout else "Nije validan odgovor (0 poena)",
        }

    rez = ocijeni_odgovor(pitanje, cist, tezina)
    if not rez.get("validno"):
        blizu = bool(rez.get("blizu"))
        prijedlog = (rez.get("prijedlog") or "").strip() or None
        if prijedlog and prijedlog.lower() == cist.lower():
            prijedlog = None
        return {
            "ok": False, "preskoceno": False, "nevezano": not blizu, "blizu": blizu,
            "prijedlog": prijedlog, "rijetkost": "nista", "km": 0, "poeni_dodano": 0,
            "poeni": poeni, "ukupno_km": ukupno_km, "brzina": "stop", "prevoz": "Stop", "ikona": "🛑",
            "lat": lat, "lon": lon, "dionica": f"{grad_a} → {grad_b}",
            "prolazni_gradovi": [],
            "poruka": f"Jesi li mislio na: {prijedlog}?" if (blizu and prijedlog) else "Nije tačan odgovor — pokušaj ponovo (0 poena)",
        }

    mult = {"lako": 0.85, "srednje": 1.0, "teško": 1.35}.get(tezina, 1.0)
    raw_rk = (rez.get("rijetkost") or "").strip().lower()
    rk = raw_rk if raw_rk in {"vrlo_cest", "srednje", "rijedak", "vrlo_rijedak"} else "srednje"

    mapa = {
        "vrlo_cest": ("Pješke", "🚶", 45, 200, "slow"),
        "srednje": ("Bicikl", "🚲", 90, 500, "medium"),
        "rijedak": ("Auto", "🚗", 160, 1000, "fast"),
        "vrlo_rijedak": ("Avion", "✈️", 260, 2000, "turbo"),
    }
    prevoz, ikona, b_km, b_pts, brzina = mapa.get(rk, mapa["srednje"])
    km = int(round(b_km * mult))
    pts = int(round(b_pts * mult))
    novi_km = ukupno_km + km
    novi_poeni = poeni + pts
    lat, lon, grad_a, grad_b = pozicija_na_ruti(novi_km)
    prolazni = gradovi_izmedju(ukupno_km, novi_km)

    try:
        conn = sqlite3.connect(DB_PATH)
        conn.execute(
            "INSERT INTO istorija (nick, pitanje, odgovor, km, poeni) VALUES (?, ?, ?, ?, ?)",
            (nick, pitanje, cist, km, pts),
        )
        conn.commit()
        conn.close()
    except Exception as e:
        print("DB INSERT ERR:", repr(e))

    return {
        "ok": True, "preskoceno": False, "nevezano": False, "blizu": False, "prijedlog": None,
        "rijetkost": rk, "km": km, "poeni_dodano": pts, "poeni": novi_poeni, "ukupno_km": novi_km,
        "brzina": brzina, "prevoz": prevoz, "ikona": ikona,
        "lat": lat, "lon": lon, "dionica": f"{grad_a} → {grad_b}",
        "prolazni_gradovi": prolazni,
        "poruka": f"+{pts} poena",
    }


@app.route("/")
def index():
    return render_template(
        "index.html",
        stanice=STANICE,
        ukupno_pitanja_solo=UKUPNO_PITANJA_SOLO,
        pitanja_po_igracu_mp=PITANJA_PO_IGRACU_MP,
    )


@app.route("/api/novo_pitanje", methods=["POST"])
def novo_pitanje():
    data = request.get_json(silent=True) or {}
    tezina = (data.get("tezina") or "srednje").lower()
    prethodna = list(data.get("prethodna", []))
    try:
        q = generisi_ai_pitanje(tezina, prethodna)
        return jsonify({"ok": True, **q})
    except Exception as e:
        print("GEMINI NOVO_PITANJE ERR:", repr(e))
        return jsonify({"ok": False, "poruka": f"AI greška: {e}"}), 500


@app.route("/api/provjeri", methods=["POST"])
def provjeri():
    data = request.get_json(silent=True) or {}
    nick = (data.get("nick") or "Igrač").strip()
    pitanje = (data.get("pitanje") or "").strip()
    odgovor = (data.get("odgovor") or "").strip()
    tezina = (data.get("tezina") or "srednje").lower()
    timeout = bool(data.get("timeout", False))
    skip = bool(data.get("skip", False))
    ukupno_km = int(data.get("ukupno_km", 0))
    poeni = int(data.get("poeni", 0))
    try:
        return jsonify(provjeri_interni(nick, pitanje, odgovor, tezina, timeout, skip, ukupno_km, poeni))
    except Exception as e:
        print("GEMINI PROVJERI ERR:", repr(e))
        return jsonify({"ok": False, "nevezano": True, "poruka": f"Greška sa AI: {e}", "prijedlog": None}), 500


@app.route("/api/soba/kreiraj", methods=["POST"])
def soba_kreiraj():
    data = request.get_json(silent=True) or {}
    nick = (data.get("nick") or "Host").strip()[:20]
    tezina = (data.get("tezina") or "srednje").lower()
    room_id = uuid.uuid4().hex[:6]
    player_id = uuid.uuid4().hex[:8]
    SOBE[room_id] = {
        "id": room_id,
        "host_id": player_id,
        "tezina": tezina,
        "status": "lobby",
        "turn_idx": 0,
        "pitanja_po_igracu": PITANJA_PO_IGRACU_MP,
        "igraci": [{
            "id": player_id,
            "nick": nick,
            "poeni": 0,
            "km": 0,
            "odigrano": 0,
            "rijetkost": {"vrlo_cest": 0, "srednje": 0, "rijedak": 0, "vrlo_rijedak": 0},
        }],
        "trenutno_pitanje": None,
        "prethodna": [],
        "zadnji_potez": None,
    }
    return jsonify({"ok": True, "room_id": room_id, "player_id": player_id, "soba": SOBE[room_id]})


@app.route("/api/soba/pridruzi", methods=["POST"])
def soba_pridruzi():
    data = request.get_json(silent=True) or {}
    room_id = (data.get("room_id") or "").strip()
    nick = (data.get("nick") or "Igrač").strip()[:20]
    soba = SOBE.get(room_id)
    if not soba:
        return jsonify({"ok": False, "poruka": "Soba ne postoji."}), 404
    player_id = uuid.uuid4().hex[:8]
    soba["igraci"].append({
        "id": player_id,
        "nick": nick,
        "poeni": 0,
        "km": 0,
        "odigrano": 0,
        "rijetkost": {"vrlo_cest": 0, "srednje": 0, "rijedak": 0, "vrlo_rijedak": 0},
    })
    return jsonify({"ok": True, "room_id": room_id, "player_id": player_id, "soba": soba})


@app.route("/api/soba/<room_id>", methods=["GET"])
def soba_stanje(room_id):
    soba = SOBE.get(room_id)
    if not soba:
        return jsonify({"ok": False, "poruka": "Soba ne postoji."}), 404
    return jsonify({"ok": True, "soba": soba})


@app.route("/api/soba/<room_id>/kick", methods=["POST"])
def soba_kick(room_id):
    soba = SOBE.get(room_id)
    if not soba:
        return jsonify({"ok": False, "poruka": "Soba ne postoji."}), 404
    data = request.get_json(silent=True) or {}
    host_id = data.get("host_id")
    target_id = data.get("target_id")
    if soba.get("host_id") != host_id:
        return jsonify({"ok": False, "poruka": "Samo host može izbaciti igrača."}), 403
    if target_id == host_id:
        return jsonify({"ok": False, "poruka": "Ne možeš izbaciti samog sebe."}), 400
    soba["igraci"] = [g for g in soba["igraci"] if g["id"] != target_id]
    return jsonify({"ok": True, "soba": soba})


@app.route("/api/soba/<room_id>/start", methods=["POST"])
def soba_start(room_id):
    soba = SOBE.get(room_id)
    if not soba:
        return jsonify({"ok": False, "poruka": "Soba ne postoji."}), 404
    if len(soba["igraci"]) < 2:
        return jsonify({"ok": False, "poruka": "Potrebna su najmanje 2 igrača."}), 400
    try:
        q = generisi_ai_pitanje(soba["tezina"], soba["prethodna"])
        soba["trenutno_pitanje"] = q
        soba["prethodna"].append(q["pitanje"])
        soba["status"] = "playing"
        soba["turn_idx"] = 0
        return jsonify({"ok": True, "soba": soba})
    except Exception as e:
        return jsonify({"ok": False, "poruka": f"AI greška: {e}"}), 500


@app.route("/api/soba/<room_id>/potez", methods=["POST"])
def soba_potez(room_id):
    soba = SOBE.get(room_id)
    if not soba:
        return jsonify({"ok": False, "poruka": "Soba ne postoji."}), 404
    data = request.get_json(silent=True) or {}
    player_id = data.get("player_id")
    odgovor = (data.get("odgovor") or "").strip()
    timeout = bool(data.get("timeout", False))
    skip = bool(data.get("skip", False))

    igraci = soba["igraci"]
    aktivni = igraci[soba["turn_idx"] % len(igraci)]
    if aktivni["id"] != player_id:
        return jsonify({"ok": False, "poruka": "Nije tvoj red."}), 403

    q = soba["trenutno_pitanje"] or {"tema": "Opšte", "pitanje": "", "opis": ""}
    prov = provjeri_interni(
        aktivni["nick"], q["pitanje"], odgovor, soba["tezina"],
        timeout, skip, aktivni["km"], aktivni["poeni"],
    )

    if not prov["ok"] and not skip and not timeout:
        soba["zadnji_potez"] = {
            "player_id": player_id,
            "nick": aktivni["nick"],
            "odgovor": odgovor,
            **prov,
        }
        return jsonify({"ok": True, "soba": soba, "rezultat": prov})

    aktivni["odigrano"] += 1
    if prov["ok"]:
        aktivni["poeni"] = prov["poeni"]
        aktivni["km"] = prov["ukupno_km"]
        rk = prov["rijetkost"]
        if rk in aktivni["rijetkost"]:
            aktivni["rijetkost"][rk] += 1

    soba["zadnji_potez"] = {
        "player_id": player_id,
        "nick": aktivni["nick"],
        "odgovor": odgovor,
        **prov,
    }

    svi_zavrsili = all(g["odigrano"] >= soba["pitanja_po_igracu"] for g in igraci)
    if svi_zavrsili:
        soba["status"] = "finished"
    else:
        for _ in range(len(igraci)):
            soba["turn_idx"] = (soba["turn_idx"] + 1) % len(igraci)
            if igraci[soba["turn_idx"]]["odigrano"] < soba["pitanja_po_igracu"]:
                break
        novo_q = generisi_ai_pitanje(soba["tezina"], soba["prethodna"])
        soba["trenutno_pitanje"] = novo_q
        soba["prethodna"].append(novo_q["pitanje"])

    return jsonify({"ok": True, "soba": soba, "rezultat": prov})


init_db()

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port, debug=not IS_CLOUD, threaded=True)