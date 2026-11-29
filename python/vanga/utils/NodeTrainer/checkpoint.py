"""Committed recovery state for one independent training invocation."""

import fcntl
import hashlib
import os
import time
from contextlib import contextmanager
from pathlib import Path

import numpy as np
import torch

from ...dataset import as_dataset, close_dataset, iter_batches


def selection_digest(data, n_features, batch_size):
  # Hash canonical rows, independently of the batch boundaries returned by Dataset.
  hashes = [hashlib.sha256() for _ in range(4)]
  source, owned = as_dataset(data, n_features)
  try:
    for x, y in iter_batches(source, batch_size, n_features):
      for digest, array in zip(hashes, (np.diff(x.indptr).astype('<i8'),
                                        x.indices.astype('<i8'), x.data.astype('<f4'),
                                        y.astype('<f4'))):
        digest.update(array.tobytes())
  finally:
    if owned:
      close_dataset(source)
  return [h.hexdigest() for h in hashes]


def remaining_batches(batches, skip_rows):
  """Advance a fresh restartable stream past exactly the committed rows."""
  for features, labels in batches:
    if skip_rows:
      skipped = min(skip_rows, len(labels))
      skip_rows -= skipped
      if skipped == len(labels):
        continue
      features, labels = features[skipped:], labels[skipped:]
    yield features, labels
  if skip_rows:
    raise ValueError('dataset ended before the saved row cursor')


def durable_save(path, value):
  temporary = path.with_suffix(path.suffix + '.partial')
  with temporary.open('wb') as stream:
    torch.save(value, stream)
    stream.flush()
    os.fsync(stream.fileno())
  temporary.replace(path)
  directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
  try:
    os.fsync(directory)
  finally:
    os.close(directory)


@contextmanager
def own_run(output, resume):
  if not resume:
    try:
      output.mkdir(parents=True, exist_ok=False)
    except FileExistsError:
      raise ValueError('output directory already exists: ' + str(output)) from None
  lock = os.open(output, os.O_RDONLY | os.O_DIRECTORY)
  try:
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    yield
  finally:
    os.close(lock)


class TrainingCheckpoint:
  def __init__(self, output, identity, resume, stop, interval):
    self.path = Path(output) / 'resume.pt'
    self.stop = stop
    self.interval = interval
    self.saved = time.monotonic()
    if resume:
      self.state = torch.load(self.path, map_location='cpu', weights_only=True)
      if self.state['version'] != 1 or self.state['identity'] != identity:
        raise ValueError('incompatible resume checkpoint: training settings or inputs changed')
    else:
      self.state = {'version': 1, 'identity': identity}
      self.commit()

  def due(self):
    return self.stop() or time.monotonic() - self.saved >= self.interval

  def commit(self):
    durable_save(self.path, self.state)
    self.saved = time.monotonic()
    if self.stop():
      raise InterruptedError('Vanga training stopped after checkpoint')


def rng_state(device):
  return {'cpu': torch.get_rng_state(),
          'cuda': torch.cuda.get_rng_state(device) if device.type == 'cuda' else None}


def restore_rng(state, device):
  torch.set_rng_state(state['cpu'])
  if device.type == 'cuda':
    torch.cuda.set_rng_state(state['cuda'], device)
