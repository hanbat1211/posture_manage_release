# ESP32 #1 - 센서 파트 (MicroPython / Thonny)
# 역할: 조도·온도 읽기, 버튼으로 작동/정지 전환
#       -> BLE 광고 데이터로 ESP32 #2에 전달, WiFi로 Firebase에 업로드
# Thonny에서 이 파일을 ESP32에 main.py 로 저장하면 전원을 켤 때 자동 실행돼요.

import time, json, struct, gc
import network, bluetooth
from machine import Pin, ADC
import dht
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
AUTH_EMAIL = "esp32_1_test@gmail.com"
AUTH_PASS = "esp32_1_test@gmail.com"

LDR_PIN = 34         # 조도 센서(ADC1 핀: 32~39). WiFi 사용 중에도 읽을 수 있어요
DHT_PIN = 4           # 온습도 센서 데이터 핀
DHT_TYPE = "DHT11"    # "DHT22" 또는 "DHT11" (테스트 결과 DHT11로 확인됨)
BTN_PIN = 27          # 버튼 한쪽은 GND (내부 풀업 사용)
LED_PIN = 2           # 보드 내장 LED: 작동 중일 때 켜짐
SENSOR_PERIOD_MS = 2000
UPLOAD_PERIOD_MS = 5000
DEVICE_NAME = b"SEAT1"   # ESP32 #2 파일의 DEVICE_NAME 과 같아야 해요

# ===== 하드웨어 =====
ldr = ADC(Pin(LDR_PIN))
ldr.atten(ADC.ATTN_11DB)
dht_sensor = dht.DHT22(Pin(DHT_PIN)) if DHT_TYPE == "DHT22" else dht.DHT11(Pin(DHT_PIN))
btn = Pin(BTN_PIN, Pin.IN, Pin.PULL_UP)
led = Pin(LED_PIN, Pin.OUT)

running = True
toggle_flag = False
_last_press = 0


def on_button(pin):
    # 버튼 눌림은 플래그만 세우고, 실제 처리는 메인 루프에서 해요
    global toggle_flag, _last_press
    now = time.ticks_ms()
    if time.ticks_diff(now, _last_press) > 300:   # 300ms 안의 중복 입력 무시
        _last_press = now
        toggle_flag = True


btn.irq(trigger=Pin.IRQ_FALLING, handler=on_button)


def read_light():
    # 0~4095 (8번 평균). 회로에 따라 밝을수록 커질 수도, 작아질 수도 있어요
    total = 0
    for _ in range(8):
        total += ldr.read_u16() >> 4
    return total // 8


def read_temp():
    try:
        dht_sensor.measure()
        return dht_sensor.temperature()
    except OSError:
        return None   # 읽기 실패 시 이전 값을 유지


# ===== WiFi / Firebase =====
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


def db_put(path, obj):
    # 성공하면 True. 401(토큰 거부)이면 한 번 다시 로그인해서 재시도해요.
    global id_token
    for _ in range(2):
        if not wlan.isconnected() and not wifi_connect():
            return False
        if not ensure_token():
            return False
        gc.collect()
        try:
            r = requests.put(DB_URL + path + ".json?auth=" + id_token, data=json.dumps(obj))
            code = r.status_code
            r.close()
        except Exception as e:
            print("업로드 실패:", e)
            return False
        if code == 200:
            return True
        if code in (401, 403):
            print("DB 거부 HTTP", code, "-> 보안 규칙/로그인 확인")
            id_token = None
            continue
        print("업로드 실패 HTTP", code)
        return False
    return False


def upload(light, temp):
    db_put("/seat/sensors", {"light": light, "temp": temp, "running": running})


# ===== BLE: 센서 값을 광고 데이터에 실어 보내요 (연결 불필요) =====
ble = bluetooth.BLE()
ble.active(True)


def update_adv(light, temp):
    t10 = -999 if temp is None else int(temp * 10)   # -999 = 온도 없음
    mfr = struct.pack("<HHhB", 0xFFFF, light, t10, 1 if running else 0)
    payload = (b"\x02\x01\x06"
               + bytes((len(DEVICE_NAME) + 1, 0x09)) + DEVICE_NAME
               + bytes((len(mfr) + 1, 0xFF)) + mfr)
    ble.gap_advertise(100000, adv_data=payload, connectable=False)


# ===== 메인 =====
def main():
    global running, toggle_flag
    wifi_connect()
    light, temp = read_light(), read_temp()
    led.value(1 if running else 0)
    update_adv(light, temp)
    last_sense = last_up = time.ticks_ms()

    while True:
        now = time.ticks_ms()

        if toggle_flag:
            toggle_flag = False
            running = not running
            led.value(1 if running else 0)
            print("작동" if running else "정지")
            update_adv(light, temp)
            upload(light, temp)

        if time.ticks_diff(now, last_sense) >= SENSOR_PERIOD_MS:
            last_sense = now
            if running:
                light = read_light()
                t = read_temp()
                if t is not None:
                    temp = t
            update_adv(light, temp)
            print("light=%d temp=%s running=%s" % (light, temp, running))

        if time.ticks_diff(now, last_up) >= UPLOAD_PERIOD_MS:
            last_up = now
            upload(light, temp)

        time.sleep_ms(20)


main()
