"""Causal waveform filtering and two-second Alpha analysis for live feedback."""

import numpy as np
from brainflow.data_filter import DataFilter, DetrendOperations, FilterTypes, WindowOperations
from scipy.signal import butter, sosfilt, sosfilt_zi


class AttentionSignal:
    def __init__(self, sample_rate_hz):
        self.sample_rate_hz = sample_rate_hz
        self.sos = np.vstack((
            butter(2, (1, 40), btype="bandpass", fs=sample_rate_hz, output="sos"),
            butter(6, (49, 51), btype="bandstop", fs=sample_rate_hz, output="sos"),
        ))
        self.initial_state = sosfilt_zi(self.sos)[:, :, None]
        self.filter_state = None
        self.training_start = None
        self.alpha_buffer = np.empty(0)
        self.window_size = 2 * sample_rate_hz
        self.nfft = DataFilter.get_nearest_power_of_two(sample_rate_hz)

    def process(self, batch, training_start):
        data = batch.data
        if self.filter_state is None:
            self.filter_state = self.initial_state * data[0]
        filtered, self.filter_state = sosfilt(self.sos, data, axis=0, zi=self.filter_state)

        if training_start is not self.training_start:
            self.training_start = training_start
            self.alpha_buffer = np.empty(0)
        powers = []
        if training_start is not None:
            _, start_index = training_start
            offset = max(0, start_index - int(batch.sample_indices[0]))
            pending = np.concatenate((self.alpha_buffer, data[offset:, 0]))
            complete = len(pending) // self.window_size * self.window_size
            for start in range(0, complete, self.window_size):
                powers.append(self.alpha_power(pending[start:start + self.window_size]))
            self.alpha_buffer = pending[complete:]
        return batch, filtered, training_start, powers

    def alpha_power(self, samples):
        data = samples.copy()
        fs = self.sample_rate_hz
        DataFilter.detrend(data, DetrendOperations.LINEAR.value)
        DataFilter.perform_bandpass(data, fs, 1.0, 40.0, 2, FilterTypes.BUTTERWORTH.value, 0)
        DataFilter.perform_bandstop(data, fs, 49.0, 51.0, 6, FilterTypes.BUTTERWORTH.value, 0)
        psd = DataFilter.get_psd_welch(data, self.nfft, self.nfft // 2, fs, WindowOperations.HAMMING.value)
        return DataFilter.get_band_power(psd, 8.0, 14.0)
