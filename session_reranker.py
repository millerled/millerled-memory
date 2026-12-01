"""Local ONNX cross-encoder reranking for a bounded BM25 prefix."""

import math
from pathlib import Path


class LocalReranker:
    def __init__(self, model_path, tokenizer_path, *, top_k=40, max_tokens=192, threads=2):
        import onnxruntime as ort
        from tokenizers import Tokenizer

        if not 1 <= top_k <= 100 or not 16 <= max_tokens <= 512 or threads < 1:
            raise ValueError('Invalid reranker limits')
        self.top_k = top_k
        self.max_tokens = max_tokens
        self.threads = threads
        self.model_path = Path(model_path)
        self.tokenizer_path = Path(tokenizer_path)
        self.tokenizer = Tokenizer.from_file(str(self.tokenizer_path))
        self.tokenizer.enable_truncation(max_length=max_tokens)
        self.tokenizer.enable_padding(pad_id=self.tokenizer.token_to_id('[PAD]') or 0)
        options = ort.SessionOptions()
        options.intra_op_num_threads = threads
        options.inter_op_num_threads = 1
        self.model = ort.InferenceSession(str(self.model_path), sess_options=options,
                                          providers=['CPUExecutionProvider'])
        self.inputs = {item.name: item.type for item in self.model.get_inputs()}
        if 'input_ids' not in self.inputs or not self.inputs.keys() <= {
            'input_ids', 'token_type_ids', 'attention_mask'
        } or any(kind != 'tensor(int64)' for kind in self.inputs.values()):
            raise ValueError('Unsupported ONNX input signature')

    def score_prefix(self, query, hits):
        import numpy as np

        scores = []
        prefix = hits[:self.top_k]
        for start in range(0, len(prefix), 16):
            batch = prefix[start:start+16]
            encodings = self.tokenizer.encode_batch([
                (query, row['observed_at'] + '\n' + row['content']) for row in batch
            ])
            fields = {'input_ids': 'ids', 'token_type_ids': 'type_ids', 'attention_mask': 'attention_mask'}
            inputs = {name: np.asarray([getattr(row, fields[name]) for row in encodings], dtype=np.int64)
                      for name in self.inputs}
            output = self.model.run(None, inputs)[0]
            if output.shape not in ((len(batch),), (len(batch), 1)):
                raise ValueError('Reranker must output one logit per pair')
            scores.extend(float(logit) for logit in output.reshape(-1))
        if not all(math.isfinite(score) for score in scores):
            raise ValueError('Reranker returned a non-finite score')
        return scores


def order_candidates(hits, scores, *, fuse=False):
    """Reorder exactly the scored prefix, preserving the BM25 tail."""
    if len(scores) > len(hits):
        raise ValueError('More scores than candidates')
    positions = list(range(len(scores)))
    semantic = sorted(positions, key=lambda i: -scores[i])
    if fuse:
        rank = {index: position for position, index in enumerate(semantic)}
        # Equal-weight reciprocal rank fusion. Ties prefer the original BM25 order.
        semantic = sorted(positions, key=lambda i: -(1 / (20 + i + 1) + 1 / (20 + rank[i] + 1)))
    return [hits[i] for i in semantic] + hits[len(scores):]
