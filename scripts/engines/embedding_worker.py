"""本地推理进程。按行接收 JSON，模型及分词器只在初始化时加载一次。"""

import json
import os
import sys

import numpy as np
import onnxruntime as ort
from tokenizers import Tokenizer


def main():
    model, tokenizer_path, limit = sys.argv[1:]
    options = ort.SessionOptions()
    options.intra_op_num_threads = max(1, (os.cpu_count() or 2) // 2)
    options.inter_op_num_threads = 1
    session = ort.InferenceSession(model, options, providers=["CPUExecutionProvider"])
    tokenizer = Tokenizer.from_file(tokenizer_path)
    tokenizer.enable_truncation(int(limit))
    tokenizer.enable_padding()
    inputs = {entry.name for entry in session.get_inputs()}
    for line in sys.stdin:
        request = json.loads(line)
        if "length" in request:
            print(
                len(tokenizer.encode(request["length"], add_special_tokens=False).ids), flush=True
            )
            continue
        encoded = tokenizer.encode_batch(request["texts"])
        ids = np.array([item.ids for item in encoded], dtype=np.int64)
        mask = np.array([item.attention_mask for item in encoded], dtype=np.int64)
        feed = {"input_ids": ids, "attention_mask": mask}
        if "token_type_ids" in inputs:
            feed["token_type_ids"] = np.zeros_like(ids)
        hidden = session.run(None, feed)[0]
        weights = mask[..., None].astype(np.float32)
        pooled = (hidden * weights).sum(axis=1) / np.clip(weights.sum(axis=1), 1e-9, None)
        pooled /= np.clip(np.linalg.norm(pooled, axis=1, keepdims=True), 1e-12, None)
        print(json.dumps(pooled.astype(np.float32).tolist(), allow_nan=False), flush=True)


if __name__ == "__main__":
    main()
