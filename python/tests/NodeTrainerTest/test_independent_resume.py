import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np
import torch

from vanga import IndependentVangaTrainer
from vanga.utils.NodeTrainer.checkpoint import TrainingCheckpoint


class IndependentResumeTest(unittest.TestCase):
  def setUp(self):
    self.tmp = tempfile.TemporaryDirectory()
    self.addCleanup(self.tmp.cleanup)
    self.root = Path(self.tmp.name)
    rng = np.random.default_rng(12)
    self.data = [(rng.normal(size=(n, 4)).astype('f'), rng.random(n).astype('f'))
                 for n in (31, 15, 17)]
    self.options = dict(independent_tries=2, n_features=4, mutation_nodes=1, extend_extra_nodes=2,
                        epochs=3, init_rows=7, node_patience=2, topology_patience=1,
                        min_improvement=.9, batch_size=6, cpu_threads=1,
                        input_mode='sparse', device='cpu', verbose=False)

  def test_resume_across_try_merge_and_pruning(self):
    def run(dest, **kw):
      return IndependentVangaTrainer(**self.options).fit(*self.data, dest, **kw)
    reference = run(self.root / 'reference')
    dest = self.root / 'resume'
    original_commit = TrainingCheckpoint.commit
    # Stop inside the second topology of try 2, then in final NODE and final pruning.
    for index, phase in enumerate(('try-node', 'merged-node', 'soft-validation', 'merged-prune', 'validation')):
      trainer = IndependentVangaTrainer(**self.options)
      def intercept(checkpoint):
        state = checkpoint.state
        completed = len(state.get('outer', {}).get('tries', []))
        node = state.get('node', {})
        partial_node = 0 < node.get('partial', (0,))[0] < 31
        stop = ((phase == 'try-node' and completed == 1 and 'search' in state and partial_node)
                or (phase == 'merged-node' and completed == 2 and partial_node)
                or (phase == 'soft-validation' and completed == 2 and
                    node.get('validation_partial', (0, 0))[1] > 0)
                or (phase == 'merged-prune' and completed == 2 and 'losses' in state.get('prune', {}))
                or (phase == 'validation' and completed == 2 and
                    'validation' in state.get('evaluation', {})))
        if stop:
          trainer.request_stop()
        original_commit(checkpoint)
      with patch.object(TrainingCheckpoint, 'commit', intercept), self.assertRaises(InterruptedError):
        trainer.fit(*self.data, dest, resume=bool(index), checkpoint_interval_seconds=0.000001)
      first = dest / 'tries/try-0001/best_node_model.pt'
      if index == 0:
        first_mtime = first.stat().st_mtime_ns
      self.assertEqual(first.stat().st_mtime_ns, first_mtime)
    for _ in range(2):
      resumed = run(dest, resume=True)
      self.assertEqual(reference.metrics_['validation_logloss'], resumed.metrics_['validation_logloss'])
      self.assertEqual(reference.metrics_['final_node_training'], resumed.metrics_['final_node_training'])
      self.assertEqual(reference.metrics_['pruning'], resumed.metrics_['pruning'])
      self.assertEqual(reference.metrics_['tries'][0]['best_step'], resumed.metrics_['tries'][0]['best_step'])
      self.assertEqual(reference.model_.topology(), resumed.model_.topology())
      for key, value in reference.model_.state_dict().items():
        self.assertTrue(torch.equal(value, resumed.model_.state_dict()[key]), key)
      self.assertEqual((reference.output_dir_ / 'best_vanga_model.vanga').read_bytes(),
                       (dest / 'best_vanga_model.vanga').read_bytes())
    self.data[0][1][0] = .99
    with self.assertRaisesRegex(ValueError, 'incompatible'):
      run(dest, resume=True)
    with self.assertRaisesRegex(ValueError, 'already exists'):
      run(dest)
