# ESP32 #2 - 액추에이터·상태 판단 파트 (MicroPython / Thonny)
# 역할: ESP32 #1의 센서 값을 BLE로 받고, Firebase에서 자세 결과를 읽어서
#       조도 -> 네오픽셀 LED, 온도 -> OLED, 자세 -> OLED 알림 을 처리해요.
# 준비물: Thonny > 도구 > 패키지 관리 에서 "micropython-ssd1306" 설치 (ssd1306.py)
# 참고: 기본 OLED 글꼴은 영문/숫자만 표시돼서 화면 문구는 영어로 썼어요.

import time, json, struct, gc
import network, bluetooth
from machine import Pin, I2C
import neopixel
import ssd1306
try:
    import urequests as requests
except ImportError:
    import requests

# ===== 설정 (본인 환경에 맞게 수정) =====
WIFI_SSID = "와이파이이름"
WIFI_PASS = "와이파이비밀번호"
DB_URL = "https://posturemanage-default-rtdb.firebaseio.com"  # 끝에 / 없이

# Firebase 로그인 (Authentication > 이메일/비밀번호)
API_KEY = "AIzaSyBKVTyS6sXuoib_CTjkBjpqEvm2HQ1PWg8"   # 콘솔 > 프로젝트 설정(톱니바퀴) > 일반 > "웹 API 키"
AUTH_EMAIL = "esp32_2_test@gmail.com"
AUTH_PASS = "esp32_2_test@gmail.com"

OLED_SCL, OLED_SDA = 22, 21
NP_PIN, NP_COUNT = 5, 12
LED_COLOR = (255, 190, 110)     # 전등 색 (따뜻한 흰색)

DEVICE_NAME = b"SEAT1"          # ESP32 #1 파일의 DEVICE_NAME 과 같아야 해요
LIGHT_ON_BELOW = 1200           # 밝기 값이 이 값보다 작으면 전등 켬
LIGHT_OFF_ABOVE = 1600          # 이 값보다 크면 전등 끔 (두 값을 다르게 두면 깜빡임 방지)
                                # 조도 센서 회로가 반대(밝을수록 값이 작음)라면 부등호를 반대로 바꾸세요
TEMP_MIN, TEMP_MAX = 20.0, 26.0 # 적정 온도 범위(℃) - 직접 정하세요
BAD_SECONDS = 5                 # 바르지 않은 자세가 이 시간 이상 이어지면 알림
LINK_TIMEOUT_MS = 10000         # 센서(BLE) 신호가 이 시간 동안 없으면 끊김으로 처리
CAM_TIMEOUT_MS = 15000          # 자세 데이터가 이 시간 동안 갱신 안 되면 카메라 꺼짐으로 처리
POSTURE_PERIOD_MS = 2000

# ===== 하드웨어 =====
i2c = I2C(0, scl=Pin(OLED_SCL), sda=Pin(OLED_SDA), freq=400000)
oled = ssd1306.SSD1306_I2C(128, 64, i2c)
np = neopixel.NeoPixel(Pin(NP_PIN), NP_COUNT)


def set_lamp(on):
    color = LED_COLOR if on else (0, 0, 0)
    for i in range(NP_COUNT):
        np[i] = color
    np.write()


def show(lines):
    oled.fill(0)
    for i, text in enumerate(lines):
        oled.text(text[:16], 0, i * 10)
    oled.show()


# ===== WiFi =====
wlan = network.WLAN(network.STA_IF)


def wifi_connect():
    wlan.active(True)
    if not wlan.isconnected():
        wlan.connect(WIFI_SSID, WIFI_PASS)
        start = time.ticks_ms()
        while not wlan.isconnected() and time.ticks_diff(time.ticks_ms(), start) < 15000:
            time.sleep_ms(200)
    print("WiFi:", wlan.ifconfig()[0] if wlan.isconnected() else "연결 실패")
    return wlan.isconnected()


# ===== BLE: ESP32 #1의 광고 데이터를 스캔해서 읽어요 =====
_IRQ_SCAN_RESULT = 5
adv_buf = None
adv_ms = None


def _irq(event, data):
    global adv_buf, adv_ms
    if event == _IRQ_SCAN_RESULT:
        addr_type, addr, adv_type, rssi, adv_data = data
        b = bytes(adv_data)
        if DEVICE_NAME in b:
            adv_buf = b
            adv_ms = time.ticks_ms()


def decode(b):
    # 광고 데이터에서 제조사 데이터(0xFF)를 꺼내 (밝기, 온도, 작동여부)로 변환
    i, mfr = 0, None
    while i + 1 < len(b):
        n = b[i]
        if n == 0:
            break
        if b[i + 1] == 0xFF:
            mfr = b[i + 2:i + 1 + n]
        i += n + 1
    if mfr and len(mfr) >= 7:
        _, light, t10, run = struct.unpack("<HHhB", mfr[:7])
        return light, (None if t10 == -999 else t10 / 10), bool(run)
    return None


# ===== Firebase: 자세 결과 읽기 =====
posture = "good"
last_beat = None
last_beat_ms = None


# ----- Firebase 로그인: 이메일/비밀번호로 토큰(idToken)을 받아 요청마다 ?auth= 로 붙여요 -----
id_token = None
token_expire_ms = 0


def sign_in():
    global id_token, token_expire_ms
    url = "https://identitytoolkit.googleapis.com/v1/accounts:signInWithPassword?key=" + API_KEY
    body = json.dumps({"email": AUTH_EMAIL, "password": AUTH_PASS, "returnSecureToken": True})
    gc.collect()
    try:
        r = requests.post(url, data=body, headers={"Content-Type": "application/json"})
        d = r.json()
        r.close()
    except Exception as e:
        print("로그인 요청 실패:", e)
        return False
    if "idToken" in d:
        id_token = d["idToken"]
        # 토큰은 보통 1시간 유효해요. 만료 5분 전에 다시 로그인해요.
        token_expire_ms = time.ticks_add(time.ticks_ms(), (int(d.get("expiresIn", "3600")) - 300) * 1000)
        print("Firebase 로그인 OK")
        return True
    msg = d.get("error", {}).get("message", "알 수 없는 오류")
    print("Firebase 로그인 실패:", msg)   # INVALID_LOGIN_CREDENTIALS, API key not valid 등
    id_token = None
    return False


def ensure_token():
    if id_token is None or time.ticks_diff(time.ticks_ms(), token_expire_ms) >= 0:
        return sign_in()
    return True


def poll_posture():
    global posture, last_beat, last_beat_ms, id_token
    if not wlan.isconnected() and not wifi_connect():
        return
    if not ensure_token():
        return
    gc.collect()
    try:
        r = requests.get(DB_URL + "/seat/posture.json?auth=" + id_token)
        code = r.status_code
        d = r.json() if code == 200 else None
        r.close()
        if code in (401, 403):
            print("DB 거부 HTTP", code, "-> 보안 규칙/로그인 확인")
            id_token = None             # 다음 주기에 다시 로그인
            return
        if d:
            posture = d.get("state", "good")
            beat = d.get("beat")
            if beat != last_beat:          # 브라우저가 살아있다는 신호
                last_beat = beat
                last_beat_ms = time.ticks_ms()
    except Exception as e:
        print("자세 읽기 실패:", e)


def temp_status(t):
    if t is None:
        return "--"
    if t > TEMP_MAX:
        return "HOT"
    if t < TEMP_MIN:
        return "COLD"
    return "OK"


# ===== 메인 =====
def main():
    show(["SEAT MONITOR", "WiFi...", ""])
    wifi_connect()
    ble = bluetooth.BLE()
    ble.active(True)
    ble.irq(_irq)
    ble.gap_scan(0, 100000, 50000)    # 계속 스캔 (WiFi와 같이 쓰려고 듀티를 낮춤)

    light, temp, running = None, None, True
    lamp_on = False
    set_lamp(False)
    seen_adv = None
    bad_since = None
    last_poll = time.ticks_add(time.ticks_ms(), -POSTURE_PERIOD_MS)

    while True:
        now = time.ticks_ms()

        # 1) 센서 값 갱신 (BLE)
        if adv_buf is not None and adv_buf != seen_adv:
            seen_adv = adv_buf
            result = decode(adv_buf)
            if result:
                light, temp, running = result
        link_ok = adv_ms is not None and time.ticks_diff(now, adv_ms) < LINK_TIMEOUT_MS

        # 2) 자세 값 갱신 (Firebase)
        if time.ticks_diff(now, last_poll) >= POSTURE_PERIOD_MS:
            last_poll = now
            poll_posture()
        cam_ok = last_beat_ms is not None and time.ticks_diff(now, last_beat_ms) < CAM_TIMEOUT_MS

        # 3) 정지 상태면 전부 끄고 안내만 표시
        if link_ok and not running:
            if lamp_on:
                lamp_on = False
                set_lamp(False)
            bad_since = None
            show(["SEAT MONITOR", "", "** PAUSED **", "Press button", "to resume"])
            time.sleep_ms(200)
            continue

        # 4) 조도 -> 전등 (히스테리시스)
        if link_ok and light is not None:
            if not lamp_on and light < LIGHT_ON_BELOW:
                lamp_on = True
                set_lamp(True)
            elif lamp_on and light > LIGHT_OFF_ABOVE:
                lamp_on = False
                set_lamp(False)

        # 5) 자세: 바르지 않은 상태가 BAD_SECONDS 이상 이어지면 알림
        if cam_ok and posture == "bad":
            if bad_since is None:
                bad_since = now
        else:
            bad_since = None
        alert = bad_since is not None and time.ticks_diff(now, bad_since) >= BAD_SECONDS * 1000

        # 6) OLED 출력
        if not link_ok:
            line_temp, line_light = "Sensor: LOST", "Light --"
        else:
            line_temp = "Temp %sC %s" % (("%.1f" % temp) if temp is not None else "--", temp_status(temp))
            line_light = "Light %s %s" % (light if light is not None else "--", "ON" if lamp_on else "OFF")
        line_pose = "Pose: NO CAM" if not cam_ok else ("Pose: BAD" if posture == "bad" else "Pose: GOOD")
        show(["SEAT MONITOR", line_temp, line_light, line_pose, "SIT UP STRAIGHT!" if alert else ""])

        time.sleep_ms(200)


main()
