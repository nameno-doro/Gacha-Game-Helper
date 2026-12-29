# -*- coding: utf-8 -*-
"""只读探针：对停住的旅馆截图复现位置裁区的 OCR 结果，定位 phone_dialogue 返回 None 的原因。"""
import sys
sys.stdout.reconfigure(encoding='utf-8')
import cv2
import numpy as np
from unicodedata import normalize

import os
SHOT = os.path.join(
    os.path.dirname(os.path.abspath(__file__)),
    'auto_mobilegame', 'ok-sp-main', 'screenshots',
    '2026-12-25_12-30-35-687_旅馆待接手_original.png',
)
REGIONS = {
    'ROOM_TITLE': (101, 45, 259, 94),
    'MODAL_TITLE': (466, 262, 626, 326),
    'counter': (36, 88, 213, 185),
    'speaker': (565, 816, 840, 868),
    'line': (570, 864, 1390, 990),
    'rows': (1000, 400, 1820, 878),
    'history': (570, 560, 1390, 990),
}

data = np.fromfile(SHOT, np.uint8)
frame = cv2.imdecode(data, cv2.IMREAD_COLOR)
print('shape', frame.shape)
from onnxocr.onnx_paddleocr import ONNXPaddleOcr
engine = ONNXPaddleOcr(use_angle_cls=False, use_npu=True, use_openvino=True)
# 触发一次初始化
_ = engine.ocr(frame)
for name, (x, y, r, b) in REGIONS.items():
    part = frame[y:b, x:r, :3]
    crop = cv2.resize(part, None, fx=2, fy=2, interpolation=cv2.INTER_CUBIC)
    res = engine.ocr(crop)
    words = []
    for item in (res[0] or ()):
        text, score = item[1]
        words.append((text, round(float(score), 3)))
    joined = ''.join(normalize('NFKC', t).replace(' ', '').replace('\u3000', '') for t, _ in words)
    print(f'== {name} {REGIONS[name]}')
    print('   words:', words)
    print('   joined:', repr(joined))
    print('   repr raw:', ascii(joined))
