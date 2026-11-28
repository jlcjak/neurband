"""neurband ML, DSP, pure table-slide IMU kinematics, and compound gesture FSM backend."""
from .schema import CLASSES, CLASS_INDEX, CLASS_NAMES, GESTURE_SPEC, FEATURE_DIM, HOP_S, WIN_S
from .features import FeatureExtractor, auto_trim_span, extract_session_features
from .imu_tracker import TableSlideTracker, TrackerConfig
from .contact import ContactQualityMonitor
from .fsm import GestureFSM, FSMConfig

__all__ = [
    "CLASSES",
    "CLASS_INDEX",
    "CLASS_NAMES",
    "GESTURE_SPEC",
    "FEATURE_DIM",
    "HOP_S",
    "WIN_S",
    "FeatureExtractor",
    "auto_trim_span",
    "extract_session_features",
    "TableSlideTracker",
    "TrackerConfig",
    "ContactQualityMonitor",
    "GestureFSM",
    "FSMConfig",
]
