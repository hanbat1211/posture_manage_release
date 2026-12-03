# ESP32 #1 - 센서 파트 (MicroPython / Thonny)
# 역할: 조도·온도·IR(착석) 읽기, 버튼으로 시스템 켜기/끄기, 앉아서 공부한 시간 측정
#       -> BLE 연결로 ESP32 #2에 전달, WiFi로 Firebase에 업로드
#       + Firebase에서 자세 결과를 읽어 BLE로 ESP32 #2에 전달 (ESP32 #2는 WiFi를 쓰지 않아요)
#
# 상태 3단계
#   OFF   : 버튼으로 끈 상태. 사람이 앉아도 작동하지 않아요 (공부 시간도 세지 않음)
#   READY : 켜져 있지만 자리에 사람이 없음 (대기)
#   ON    : 켜져 있고 IR 센서가 사람을 감지 -> 작동 (공부 시간 측정, ESP32 #2 전등·자세 알림)
#
# WiFi가 없어도 센서·버튼·IR·공부 시간 측정·BLE 전송은 계속 동작해요.
#   (Firebase 업로드와 "오늘 기록 이어서 세기"만 WiFi가 필요해요)
# Firebase 저장 위치
#   /seat/sensors            : 조도, 온도, IR, 상태
#   /timer/2026-12-03/seconds: 그날 앉아서 공부한 시간(초). 날짜는 한국 시간 기준
# Thonny에서 이 파일을 ESP32에 main.py 로 저장하면 전원을 켤 때 자동 실행돼요.

import time, json, struct, gc
import network, bluetooth
from machine import Pin, ADC
from micropython import const
import dht
try:
    import ntptime
except ImportError:
    ntptime = None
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

LDR_PIN = 34          # 조도 센서 (ADC1 핀: 32~39). WiFi 사용 중에도 읽을 수 있어요
DHT_PIN = 4           # 온습도 센서 데이터 핀
DHT_TYPE = "DHT11"    # "DHT22" 또는 "DHT11" (테스트 결과 DHT11로 확인됨)
IR_PIN = 35           # IR 센서 OUT. 35번은 입력 전용 핀이라 내부 풀업이 없어요 (모듈 출력을 그대로 연결)
IR_ACTIVE_LOW = True  # 사람을 감지하면 0(LOW)을 내는 IR 장애물 감지 모듈이면 True,
                      # 감지할 때 1(HIGH)을 내는 센서면 False (아래 출력의 IR= 값으로 확인)
SIT_MS = 1000         # 이 시간 동안 계속 감지되면 "앉음"
LEAVE_MS = 5000       # 이 시간 동안 계속 감지가 없으면 "자리 비움" (잠깐 움직이는 건 무시)
BTN_PIN = 27          # 버튼 한쪽은 GND (내부 풀업 사용)
LED_PIN = 2           # 보드 내장 LED: ON=켜짐, READY=깜빡임, OFF=꺼짐

SENSOR_PERIOD_MS = 2000   # 조도·온도 읽기 주기
BLE_PERIOD_MS = 1000      # ESP32 #2로 보내는 주기 (상태가 바뀌면 바로 보냄)
UPLOAD_PERIOD_MS = 5000   # Firebase 업로드 주기 (상태가 바뀌면 바로 올림)
POSTURE_PERIOD_MS = 2000  # ON일 때 Firebase에서 자세를 읽어 ESP32 #2로 넘기는 주기
CAM_TIMEOUT_MS = 15000    # 자세가 이 시간 동안 갱신되지 않으면 카메라(앱) 꺼짐으로 봐요
WIFI_RETRY_MS = 20000     # WiFi가 안 되면 이 간격으로 다시 연결 시도
HTTP_TIMEOUT = 5          # Firebase 요청 제한 시간(초)
TZ_HOURS = 9              # 한국 시간(UTC+9). 날짜 폴더 이름의 기준이에요 (HTML과 같아야 함)
NTP_HOST = "pool.ntp.org"

DEVICE_NAME = b"SEAT1"    # ESP32 #2 파일의 DEVICE_NAME 과 같아야 해요
# BLE 서비스/특성 주소(UUID) - ESP32 #2 파일과 같아야 해요
SVC_UUID = bluetooth.UUID("6f1c0001-2b7d-4e8a-9c3f-5a4b3c2d1e0f")
CHR_UUID = bluetooth.UUID("6f1c0002-2b7d-4e8a-9c3f-5a4b3c2d1e0f")

OFF, READY, ON = 0, 1, 2
STATE_NAME = ("off", "ready", "on")

# ===== 하드웨어 =====
ldr = ADC(Pin(LDR_PIN))
ldr.atten(ADC.ATTN_11DB)
dht_sensor = dht.DHT22(Pin(DHT_PIN)) if DHT_TYPE == "DHT22" else dht.DHT11(Pin(DHT_PIN))
ir_pin = Pin(IR_PIN, Pin.IN)
btn = Pin(BTN_PIN, Pin.IN, Pin.PULL_UP)
led = Pin(LED_PIN, Pin.OUT, value=0)

enabled = True        # 버튼으로 바뀌는 값 (False = OFF)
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


def ir_detected():
    v = ir_pin.value()
    return v == 0 if IR_ACTIVE_LOW else v == 1


def hms(sec):
    return "%02d:%02d:%02d" % (sec // 3600, sec % 3600 // 60, sec % 60)


# ===== 시간 (날짜 폴더 이름용) =====
ntp_ok = False


def time_valid():
    # 전원을 막 켠 ESP32 시계는 2000년이에요. 인터넷 시간으로 맞춘 뒤에만 날짜를 써요
    return time.localtime()[0] >= 2024


def today_key():
    if not time_valid():
        return None
    t = time.localtime(time.time() + TZ_HOURS * 3600)
    return "%04d-%02d-%02d" % (t[0], t[1], t[2])


def sync_time():
    global ntp_ok
    if ntptime is None:
        return
    try:
        ntptime.host = NTP_HOST
        ntptime.settime()          # ESP32 시계를 UTC로 맞춰요 (날짜 계산 때 +9시간)
        ntp_ok = True
        print("시간 동기화 OK, 오늘:", today_key())
    except Exception as e:
        print("시간 동기화 실패:", e)


# ===== WiFi (기다리지 않는 방식: 연결이 안 돼도 다른 기능은 계속 돌아가요) =====
wlan = network.WLAN(network.STA_IF)
wlan.active(True)
_wifi_try = None


def wifi_service():
    global _wifi_try
    if wlan.isconnected():
        return True
    now = time.ticks_ms()
    if _wifi_try is None or time.ticks_diff(now, _wifi_try) >= WIFI_RETRY_MS:
        _wifi_try = now
        try:
            wlan.disconnect()
        except Exception:
            pass
        try:
            wlan.connect(WIFI_SSID, WIFI_PASS)
            print("WiFi 연결 시도:", WIFI_SSID)
        except Exception as e:
            print("WiFi 연결 시도 실패:", e)
    return False


# ===== Firebase (REST) =====
_timeout_ok = True


def http(method, url, body=None):
    # (HTTP 코드, 응답 글자)를 돌려줘요
    global _timeout_ok
    gc.collect()
    kw = {}
    if body is not None:
        kw["data"] = body
        kw["headers"] = {"Content-Type": "application/json"}
    if _timeout_ok:
        try:
            r = requests.request(method, url, timeout=HTTP_TIMEOUT, **kw)
        except TypeError:          # 오래된 urequests는 timeout을 몰라요
            _timeout_ok = False
            r = requests.request(method, url, **kw)
    else:
        r = requests.request(method, url, **kw)
    try:
        return r.status_code, r.text
    finally:
        r.close()


# ----- Firebase 로그인: 이메일/비밀번호로 토큰(idToken)을 받아 요청마다 ?auth= 로 붙여요 -----
id_token = None
token_expire_ms = 0
next_login_ms = None


def sign_in():
    global id_token, token_expire_ms, next_login_ms
    next_login_ms = time.ticks_add(time.ticks_ms(), 30000)   # 실패하면 30초 뒤에 다시 시도
    url = "https://identitytoolkit.googleapis.com/v1/accounts:signInWithPassword?key=" + API_KEY
    body = json.dumps({"email": AUTH_EMAIL, "password": AUTH_PASS, "returnSecureToken": True})
    try:
        code, text = http("POST", url, body)
        d = json.loads(text)
    except Exception as e:
        print("로그인 요청 실패:", e)
        return False
    if "idToken" in d:
        id_token = d["idToken"]
        # 토큰은 보통 1시간 유효해요. 만료 5분 전에 다시 로그인해요.
        token_expire_ms = time.ticks_add(time.ticks_ms(), (int(d.get("expiresIn", "3600")) - 300) * 1000)
        print("Firebase 로그인 OK")
        return True
    print("Firebase 로그인 실패:", d.get("error", {}).get("message", "HTTP %d" % code))
    id_token = None
    return False


def ensure_token():
    now = time.ticks_ms()
    if id_token is not None and time.ticks_diff(now, token_expire_ms) < 0:
        return True
    if next_login_ms is not None and time.ticks_diff(now, next_login_ms) < 0:
        return False
    return sign_in()


fb_ok_ms = None     # 마지막으로 Firebase 요청이 성공한 시각 (ESP32 #2 화면에 연결 상태로 보내요)


def fb(method, path, obj=None):
    # Firebase 요청. 보냈으면 (HTTP 코드, 응답), 못 보냈으면 (None, None)
    global id_token, fb_ok_ms
    body = None if obj is None else json.dumps(obj)
    for _ in range(2):
        if not wlan.isconnected() or not ensure_token():
            return None, None
        try:
            code, text = http(method, DB_URL + path + ".json?auth=" + id_token, body)
        except Exception as e:
            print("Firebase 요청 실패:", e)
            return None, None
        if code in (401, 403):
            print("DB 거부 HTTP", code, "-> 보안 규칙/로그인 확인")
            id_token = None            # 한 번 다시 로그인해서 재시도
            continue
        if code == 200:
            fb_ok_ms = time.ticks_ms()
        return code, text
    return None, None


# ===== 공부 시간 =====
# 오늘 공부 시간 = Firebase에 있던 오늘 기록(base_sec) + 이번에 센 시간(acc_ms)
date_key = None     # 오늘 날짜 "YYYY-MM-DD" (인터넷 시간으로 맞추기 전에는 None)
base_sec = 0
acc_ms = 0
gap_ms = 0          # 앉아 있는 중 잠깐 감지가 끊긴 시간: 다시 감지되면 더하고, 자리를 떠나면 버려요
loaded = False      # 오늘 기록을 Firebase에서 불러왔는지 (불러오기 전에는 기록을 덮어쓰지 않아요)


def study_sec():
    return base_sec + acc_ms // 1000


def load_today():
    global base_sec, loaded
    code, text = fb("GET", "/timer/" + date_key + "/seconds")
    if code != 200:
        return
    try:
        v = json.loads(text)
    except ValueError:
        v = None
    base_sec = int(v) if isinstance(v, (int, float)) else 0
    loaded = True
    print("오늘(%s) 기록 %s 불러옴 -> 이어서 셈: %s" % (date_key, hms(base_sec), hms(study_sec())))


def upload(light, temp, ir, state):
    # 센서 값과 오늘 공부 시간을 한 번의 요청으로 올려요 (여러 경로 동시 업데이트)
    body = {"seat/sensors": {"light": light, "temp": temp, "ir": 1 if ir else 0,
                             "state": STATE_NAME[state], "updated": {".sv": "timestamp"}}}
    if date_key and loaded:
        s = study_sec()
        body["timer/" + date_key] = {"seconds": s, "hms": hms(s), "updated": {".sv": "timestamp"}}
    code, _ = fb("PATCH", "/", body)
    if code is not None and code != 200:
        print("업로드 실패 HTTP", code)
    return code == 200


# ===== 자세: Firebase에서 읽어 ESP32 #2에 BLE로 넘겨줘요 =====
POSE_CODE = {"good": 1, "turtle": 2, "bad": 3}     # 0 = 아직 모름
POSE_NAME = ("-", "good", "turtle", "bad")
posture_code = 0
last_beat = None
beat_seen = False
last_beat_ms = None


def poll_posture():
    # 앱이 2초마다 올리는 /seat/posture 를 읽어요. beat 값이 바뀌면 앱 카메라가 살아 있는 거예요
    global posture_code, last_beat, beat_seen, last_beat_ms
    code, text = fb("GET", "/seat/posture")
    if code != 200:
        return
    try:
        d = json.loads(text)
    except ValueError:
        return
    if not isinstance(d, dict):
        return
    posture_code = POSE_CODE.get(d.get("state"), 0)
    beat = d.get("beat")
    if beat_seen and beat != last_beat:
        last_beat_ms = time.ticks_ms()
    last_beat = beat
    beat_seen = True


def link_flags(wifi):
    # ESP32 #2 화면용 연결 상태: 1 = WiFi, 2 = Firebase 정상, 4 = 자세가 최근 갱신됨(카메라 켜짐)
    now = time.ticks_ms()
    f = 0
    if wifi:
        f |= 1
        if fb_ok_ms is not None and time.ticks_diff(now, fb_ok_ms) < 15000:
            f |= 2
            if last_beat_ms is not None and time.ticks_diff(now, last_beat_ms) < CAM_TIMEOUT_MS:
                f |= 4
    return f


# ===== BLE: ESP32 #2가 연결해 오면 1초마다 값을 보내줘요 (이 보드는 "주변기기" 역할) =====
_IRQ_CENTRAL_CONNECT = const(1)
_IRQ_CENTRAL_DISCONNECT = const(2)
_FLAG_READ = const(0x0002)
_FLAG_NOTIFY = const(0x0010)

ble = bluetooth.BLE()
ble.active(True)
try:
    ble.config(gap_name=DEVICE_NAME.decode())
except Exception:
    pass
((h_data,),) = ble.gatts_register_services(((SVC_UUID, ((CHR_UUID, _FLAG_READ | _FLAG_NOTIFY),)),))
conns = set()
seq = 0
_u = bytes(SVC_UUID)
ADV = (b"\x02\x01\x06"                                              # 일반 BLE 장치
       + bytes((len(DEVICE_NAME) + 1, 0x09)) + DEVICE_NAME          # 이름 (ESP32 #2가 이 이름으로 찾아요)
       + bytes((len(_u) + 1, 0x07)) + _u)                           # 서비스 UUID
last_adv = 0


def advertise():
    global last_adv
    last_adv = time.ticks_ms()
    try:
        ble.gap_advertise(250000, adv_data=ADV)     # 0.25초 간격, 연결 가능
    except OSError as e:
        print("BLE 광고 오류:", e)


def ble_irq(event, data):
    if event == _IRQ_CENTRAL_CONNECT:
        conns.add(data[0])
        print("BLE: ESP32 #2 연결됨")
    elif event == _IRQ_CENTRAL_DISCONNECT:
        conns.discard(data[0])
        print("BLE: 연결 끊김 -> 다시 기다리는 중")
        advertise()


ble.irq(ble_irq)


def ble_send(light, temp, ir, state, study, wifi):
    # 보내는 값 13바이트: 조도(2) 온도x10(2) IR(1) 상태(1) 오늘 공부 초(4) 순번(1) 자세(1) 연결 상태(1)
    global seq
    seq = (seq + 1) & 0xFF
    t10 = -999 if temp is None else int(temp * 10)    # -999 = 온도 없음
    data = struct.pack("<HhBBIBBB", light, t10, 1 if ir else 0, state, study, seq,
                       posture_code, link_flags(wifi))
    try:
        ble.gatts_write(h_data, data)
        for c in tuple(conns):
            ble.gatts_notify(c, h_data)
    except OSError as e:
        print("BLE 전송 오류:", e)


# ===== 메인 =====
def main():
    global toggle_flag, enabled, acc_ms, gap_ms, base_sec, date_key, loaded
    print("ESP32 #1 시작 (WiFi가 없어도 센서·BLE·공부 시간 측정은 동작해요)")
    advertise()
    light, temp = read_light(), read_temp()
    present = False           # IR 기준 "앉아 있음" (짧은 끊김은 무시한 값)
    raw = False
    raw_since = None
    last_seen = time.ticks_ms()
    state = None
    prev = last_sense = last_ble = last_up = time.ticks_ms()
    last_pose = time.ticks_add(prev, -POSTURE_PERIOD_MS)
    wifi_was = False
    next_ntp = None
    next_load = None
    force = True

    while True:
        now = time.ticks_ms()
        dt = time.ticks_diff(now, prev)
        prev = now

        # 1) 버튼: OFF <-> 켜짐
        if toggle_flag:
            toggle_flag = False
            enabled = not enabled
            print("버튼 ->", "켜짐" if enabled else "OFF")

        # 2) IR 착석 판단
        raw = ir_detected()
        if raw:
            last_seen = now
            if not present:
                if raw_since is None:
                    raw_since = now
                elif time.ticks_diff(now, raw_since) >= SIT_MS:
                    present = True
        else:
            raw_since = None
            if present and time.ticks_diff(now, last_seen) >= LEAVE_MS:
                present = False

        # 3) 상태 결정: OFF / READY / ON
        new_state = OFF if not enabled else (ON if present else READY)
        if new_state != state:
            state = new_state
            print("상태 ->", STATE_NAME[state].upper(), "(오늘 공부 %s)" % hms(study_sec()))
            force = True

        # 4) 공부 시간: ON일 때만 세요
        if state == ON:
            if raw:
                acc_ms += dt + gap_ms
                gap_ms = 0
            else:
                gap_ms += dt
        else:
            gap_ms = 0

        # 5) WiFi · 인터넷 시간 · 오늘 기록 불러오기
        wifi = wifi_service()
        if wifi != wifi_was:
            wifi_was = wifi
            print("WiFi 연결됨: " + wlan.ifconfig()[0] if wifi else "WiFi 끊김 (WiFi 없이 계속 동작)")
        if wifi and not ntp_ok and (next_ntp is None or time.ticks_diff(now, next_ntp) >= 0):
            next_ntp = time.ticks_add(now, 60000)
            sync_time()
        key = today_key()
        if key != date_key:
            if date_key is not None and key is not None:    # 자정이 지났어요
                if loaded and wifi:
                    upload(light, temp, raw, state)          # 어제 기록 마무리
                print("날짜 변경:", date_key, "->", key)
                base_sec = 0
                acc_ms = 0
                gap_ms = 0
            date_key = key
            loaded = False
            next_load = None
        if date_key and not loaded and wifi and (next_load is None or time.ticks_diff(now, next_load) >= 0):
            next_load = time.ticks_add(now, 10000)
            load_today()

        # 6) 조도·온도 읽기
        if time.ticks_diff(now, last_sense) >= SENSOR_PERIOD_MS:
            last_sense = now
            light = read_light()
            t = read_temp()
            if t is not None:
                temp = t
            print("[%s] IR=%d light=%d temp=%s 공부=%s 자세=%s WiFi=%s BLE=%s" % (
                STATE_NAME[state].upper(), 1 if raw else 0, light, temp, hms(study_sec()),
                POSE_NAME[posture_code], "O" if wifi else "X", "연결" if conns else "대기"))

        # 7) 자세 읽기: ON일 때만 Firebase에서 읽어 ESP32 #2로 넘겨요
        pose_changed = False
        if wifi and state == ON and time.ticks_diff(now, last_pose) >= POSTURE_PERIOD_MS:
            last_pose = now
            before = posture_code
            poll_posture()
            pose_changed = posture_code != before      # 자세가 바뀌면 바로 보내요

        # 8) BLE 전송 (ESP32 #2가 쓰는 값은 모두 여기로 가요)
        if force or pose_changed or time.ticks_diff(now, last_ble) >= BLE_PERIOD_MS:
            last_ble = now
            ble_send(light, temp, raw, state, study_sec(), wifi)
        if not conns and time.ticks_diff(now, last_adv) >= 30000:
            advertise()        # 혹시 광고가 멈췄을 때를 대비해 30초마다 다시 시작

        # 9) Firebase 업로드
        if wifi and (force or time.ticks_diff(now, last_up) >= UPLOAD_PERIOD_MS):
            last_up = now
            upload(light, temp, raw, state)
        force = False

        # 10) 보드 LED로 상태 표시
        if state == ON:
            led.value(1)
        elif state == READY:
            led.value((now // 500) % 2)
        else:
            led.value(0)

        time.sleep_ms(50)


main()
