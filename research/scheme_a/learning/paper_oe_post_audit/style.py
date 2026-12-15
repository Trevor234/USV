"""Frozen evidence, reconciliation, and publication terminology."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import math
import re
from dataclasses import dataclass
from pathlib import Path
from statistics import mean

import numpy as np

PACKAGE_DIR = Path(__file__).resolve().parent
PRODUCTS = Path('/home/trevor/MPC/03_方案A_研发全周期产物库/08_后续研发与新批次产物')
POST_AUDIT = PRODUCTS / 'scheme_A_oe_paper_20261215_v9_fix'
PAPER_DIR = POST_AUDIT / 'paper'
TECTONIC = PRODUCTS / 'scheme_A_oe_paper_v8_work/tools/tectonic'
ROOTS = {
    '@': PACKAGE_DIR.parents[1],
    'work': PRODUCTS / 'scheme_A_v9_post_audit_work',
    'old': PRODUCTS / 'scheme_A_oe_paper_v9_horizon_ppo_work',
    'older': PRODUCTS / 'scheme_A_oe_paper_v8_adaptive_gp_nmpc_work',
    'stage': POST_AUDIT / 'stage1_eval',
    'new': POST_AUDIT,
    'bib': PACKAGE_DIR.parent / 'paper_oe_v9/bibliography',
}

# Paths are relative to the roots above. Digests pin file bytes, including progress headers.
SOURCES = {
    'contract': ('@/src/usv_research_safety_cpp/model/contract_controlled_sim_energy_v2.json',
        'bf413e6903cf59e8b9def3157d78c6edc223b474c3ee93974a492888016c2452'),
    'd0': ('old/d0_probe/d0_leverage_summary.json',
        'deccf5fe70c57ad36a3867be4d2030b38cb966c01141da4e0c76d66c1d941b77'),
    'd2_baselines': ('old/d2_eval/wp_d2_final_test_summary.json',
        'ded63690998cbe1a23908c1860f0987e7ff15495ad78413e8dcc6fe9986c7464'),
    'd2_progress': ('old/d2_eval/progress_d2_suite_ab.jsonl',
        'd48b4a425d0e735a807b2ac52416883a958d81c4e2fd38fc987ed56ea534ccaf'),
    'wo00_sealed': ('work/wo_00_baseline/sealed_scorecard.json',
        '7971a1cc1f0d9b7ef128303df2ebb3ad7a958eaec432089379d4a3f13b05ed2b'),
    'wo01a_decouple': ('work/wo_01a_decouple/scorecard.json',
        'ee76f46af4c02403dd81211c170bbb95ae4da6e243a9d595257499f30d5144de'),
    'wo02a_kinematic': ('work/wo_02a_kinematic_audit/yaw_rate_consistency_audit.json',
        '796320c7feb5eca3a1d5b4c9e183db46507066c6b1c39e57e86df57bbc17c797'),
    'wo02b_yaw_ab': ('work/wo_02b_yaw_rate_consistency/wo_02b_comparison.json',
        '201c47d98ec6bc07ef5efa8c2571e47a4b6d955305159099d957e79ff0ead638'),
    'wo03_e1': ('work/wo_03_trust_gate/suite_e1_summary.json',
        'd2cd9e22422f66cb026f7baaf20c42aa4431f1fd84f06294b876d760a6b5ec7f'),
    'wo03_static': ('work/wo_03_trust_gate/suite_ab/summary.json',
        '6e435e385d38b956a93d2a34098c4411e93bb0f6ebea849578f4d39a0fb06592'),
    'wo04a_rti': ('work/wo_04a_rti_audit/rti_audit.json',
        'ab4fc77508751888639b08ceb874c69152c354d35ee7d82bc0727bf92e34c4d3'),
    'wo05a_calib': ('work/wo_05_retrain_and_unseen_eval/calibration_s42_selection.json',
        '7045a05c563a4e5350fa12fed19df56b9dbd56a80e925e69bac91f048953cc59'),
    'wo05b_heldout_v2': ('new/eval_v9_fix_ws/heldout_648_v2_scorecard.json',
        '89e687502176fc4de62d05dffb92c026cd44559379e242f2d89b931ff9e97da2'),
    'heldout_progress': ('new/eval_v9_fix_ws/heldout_648_progress.jsonl',
        '7260d71b42c2cde738aafc2a2d8002e4a3d66f94ad18b008e424832dc3027ae4'),
    'wo05b_unseen_v2': ('new/eval_v9_fix_ws/unseen_acceptance_v2_scorecard.json',
        '2b466410f8cb6918fb7211ac7296dd2e24d523f05be31cff292a3699e7dad6bd'),
    'unseen_progress': ('new/eval_v9_fix_ws/unseen_acceptance_progress.jsonl',
        'e0259d0de6fc3ece63d5c2a419d7d6c82f8d94a338aa3b3fd24dfadbd3ff966e'),
    'wo06_hw': ('new/eval_v9_fix_ws/hardware_sensitivity_report.json',
        '137a92ffd254beae602150eae4a59b5bb0f5914aa5dbcad779bf6fe45da14fa2'),
    'hardware_progress': ('new/eval_v9_fix_ws/hardware_sensitivity_progress.jsonl',
        '6a266cce7d1c5fcc344f9f4f931227c4fed0b2446ea378eb44e9b00797398a87'),
    'wo09a_attr': ('new/eval_v9_fix_ws/wo_09a_ep53_attribution/ep53_attribution_report.json',
        '9e162002973a9c015b444ce183df919140310ed49ba44cfdc6574bdcc430576c'),
    'stage1a_switching': ('new/stage1_eval/switching_e1/switching_summary.json',
        '30ee507eaad957c4c3b4ce14f87f3908d04d2e8c2fdb464024433b0f49651fb0'),
    'switching_traces': ('new/stage1_eval/switching_e1/switching_traces.json',
        '644f0a5e83b2f95017a38545a35d166f7f15e38a28ce660674511fd091dca721'),
    'switching_progress': ('new/stage1_eval/switching_e1/switching_progress.jsonl',
        '09f9844d0fff54609f938c3d21066bb8766cb26ef0a09e66f0823a41a5fbf274'),
    'stage1a_guidance': ('new/stage1_eval/guidance_e2/guidance_summary.json',
        '6f20955bc0cabe3834086dfda4216792cf5dfc54402d1bbc0edaa2f23f3d69a6'),
    'stage1a_cpp': ('new/stage1_eval/cpp_parity_post_audit.json',
        '395ef80bf06dbe6d7cbca2625f7020f5a88933e77a4ea434a0ddb3850334eae8'),
    'stage1b_ros2': ('new/stage1_eval/ros2_sil_148/ros2_post_audit_summary.json',
        '7f4c070654a52e28e9310ff6f9e1bfce0f13a784c4ee45da8e9f065bc6f4f934'),
    'ros_heldout': ('new/stage1_eval/ros2_sil_148/ros2_144_progress.jsonl',
        '28c4013d4fb53502907387b0ab84af704094ec7ed7aa167f369d24bb50f358fc'),
    'ros_unseen': ('new/stage1_eval/ros2_sil_148/ros2_hairpin_progress.jsonl',
        '863dc5619acc27fb25d00f02a0724b5e4f62da8d22d59f7dfce9d8dabe8bd48d'),
    'policy_s42': ('new/policies/v9_fix_ws_s42/horizon_policy.json',
        'de00f8cd0abd30911167d583e95440d4388941b64c1cbd39e8e339825a5da7e5'),
    'policy_s101': ('new/policies/v9_fix_ws_s101/horizon_policy.json',
        '6373122c086fa8c76b2a7f08bb8595f86ab877ed02a8dd0d0f7d949d3d1e8520'),
    'policy_s202': ('new/policies/v9_fix_ws_s202/horizon_policy.json',
        'c103abf91174e97a629b678104070fe26ee70cb200a8c49e827b4086c0590b56'),
    'routes': ('@/learning/eval_v9_unseen_acceptance.py',
        '40a38675d1b19ddc046f2ff80982c71040b993de7aded610503ae055878f81b1'),
    'bib_audit': ('bib/v8_audit.json',
        '44a721d54b4866676d8e993cdb21bd1a41c76ee4be5208723bfb1cf25d52b1fe'),
    'bib_text': ('bib/v8_verified.bib',
        '1fc48cbfd14c7fd11811bf4b9d969ee65d049d95ce1670bca88b8df7d6ee95aa'),
    'bib_crossref': ('bib/option_b_crossref.json',
        '22108ae07bc290a56640a08468f984b8002aaae1453555de498235d573e8c59f'),
    'calibration_lock': ('work/wo_05_retrain_and_unseen_eval/calibration_lock_summary.md',
        '75d15c6e8f2b6883c1db4fbb4a1f3ea37d8edd6df0d6966df7c7c40a46fadc6e'),
    'training': ('new/policies/v9_fix_ws_s101/train_summary.json',
        '2b9f738e581b4a6283df896351b46423fbd1fcf269542180127a281cc1af6e64'),
    'scorecard_code': ('@/learning/audit_v9_scorecard.py',
        '2bfff4448f48806fdea5119323a0d112453ada732f3949260a3a232cbee3a4c9'),
    'solver_layout': ('@/src/usv_acados/src/model_api.cpp',
        '810af9b52be696e5bbd4643e5303ad660a6e03b3205a71163ac36a06000bc0d1'),
    'acceptance_code': ('@/learning/acceptance_metrics.py',
        'ff7daa9707aee2f4eb7bd5a23a0b5a82a7bbee1ffeb0e6cf5c20d633fee51ade'),
    'heldout_code': ('@/learning/eval_v9_wo5_heldout.py',
        '87671b6f8a5e51ee5f5aa513d1ff9c84f480ec9c309c199f2141bd1d6e1c0894'),
    'switching_code': ('@/learning/eval_post_audit_switching_guidance.py',
        '0f088cbb965615731957fb89dbbd5ff355e42f385c2fb1b5d87a796228d619d3'),
    'ros_code': ('@/learning/run_ros2_post_audit_144.py',
        '6ff45b46a67031fa81931301544a0663072ab3ea1d0b4bad1cab4c1c7cdb7d4c'),
    'e1_code': ('@/learning/eval_v9_post_audit_e1.py',
        '64a89b3de50492e746c403d11f7094ecc198d8b9c5e40491b200f5c4eb089fe0'),
    'legacy_progress': ('older/eval/progress_suite_ab.jsonl',
        '568834bf254c42ab291acc08f607a6d73a55cb07b1691883ef7ff749c65b2fda'),
    'guidance:e2_figure8_negative_combination_adaptive_gp_dob_nmpc_discrete.csv': ('new/stage1_eval/guidance_e2/csv/e2_figure8_negative_combination_adaptive_gp_dob_nmpc_discrete.csv',
        '09ea176ed1dc8b8b410646881a4153da8e3e15ad92b9dba3156d89d51c524369'),
    'guidance:e2_figure8_negative_combination_adaptive_gp_dob_nmpc_monotonic.csv': ('new/stage1_eval/guidance_e2/csv/e2_figure8_negative_combination_adaptive_gp_dob_nmpc_monotonic.csv',
        '9a1ab1d705d0afa6471cc74aeea974b433c8c2b47825a7e80da0e1f5b6ff469c'),
    'guidance:e2_figure8_negative_combination_d12_2a_discrete.csv': ('new/stage1_eval/guidance_e2/csv/e2_figure8_negative_combination_d12_2a_discrete.csv',
        '26d029506d27f610ec15559bd94ca598136bf0e475ee0e51e3988ef70a7e4429'),
    'guidance:e2_figure8_negative_combination_d12_2a_monotonic.csv': ('new/stage1_eval/guidance_e2/csv/e2_figure8_negative_combination_d12_2a_monotonic.csv',
        'd57acd7d26702e78a1155ccb82c237a8c2879b5ee7661e1b8aa17b0859622821'),
    'guidance:e2_figure8_negative_combination_dob_nmpc_monotonic.csv': ('new/stage1_eval/guidance_e2/csv/e2_figure8_negative_combination_dob_nmpc_monotonic.csv',
        '9353142a510c14bd49fb6b5fe56c5f79d25de318a33800917c5b1c06effe2581'),
    'guidance:e2_figure8_negative_combination_gp_dob_nmpc_monotonic.csv': ('new/stage1_eval/guidance_e2/csv/e2_figure8_negative_combination_gp_dob_nmpc_monotonic.csv',
        'ea49d67000be68479e0182ff9440c0abf49147a3c540ff63926a92b8f333c174'),
    'guidance:e2_figure8_negative_combination_v9_fix_ws_s101_discrete.csv': ('new/stage1_eval/guidance_e2/csv/e2_figure8_negative_combination_v9_fix_ws_s101_discrete.csv',
        '0335c6ebaf912f3814a7be89fb2d41abd8c38cf26c34a1836fd8161a6b95348a'),
    'guidance:e2_figure8_negative_combination_v9_fix_ws_s101_monotonic.csv': ('new/stage1_eval/guidance_e2/csv/e2_figure8_negative_combination_v9_fix_ws_s101_monotonic.csv',
        '6ee24b389368fa6a472524033ce5ea7fccdd4a06bc2be5d269d9a7561c105441'),
    'guidance:e2_figure8_negative_combination_v9_fix_ws_s202_monotonic.csv': ('new/stage1_eval/guidance_e2/csv/e2_figure8_negative_combination_v9_fix_ws_s202_monotonic.csv',
        '77eb8c9f711052daa00e4e2045ec439c8cfff6d288b4b6059870dda24da7fa5a'),
    'guidance:e2_figure8_negative_combination_v9_fix_ws_s42_monotonic.csv': ('new/stage1_eval/guidance_e2/csv/e2_figure8_negative_combination_v9_fix_ws_s42_monotonic.csv',
        'b5e7f034fd158b00f821e509b4c0f6b0f9faa392eee4ace893a69ea660536a44'),
    'guidance:e2_figure8_nominal_adaptive_gp_dob_nmpc_discrete.csv': ('new/stage1_eval/guidance_e2/csv/e2_figure8_nominal_adaptive_gp_dob_nmpc_discrete.csv',
        '91a78af30da4999c432bfc01b8c3afa8ef19dc8b3f215349d626b965592db928'),
    'guidance:e2_figure8_nominal_adaptive_gp_dob_nmpc_monotonic.csv': ('new/stage1_eval/guidance_e2/csv/e2_figure8_nominal_adaptive_gp_dob_nmpc_monotonic.csv',
        'd89a449eac321b9f4acf10974f0f9d69173d8012ebed8d3631771962a606cd1b'),
    'guidance:e2_figure8_nominal_d12_2a_discrete.csv': ('new/stage1_eval/guidance_e2/csv/e2_figure8_nominal_d12_2a_discrete.csv',
        'f03da09459f9f041eb9e8a66e6f2a5fea0fc85852bcfb3539bc03a0192fb56f9'),
    'guidance:e2_figure8_nominal_d12_2a_monotonic.csv': ('new/stage1_eval/guidance_e2/csv/e2_figure8_nominal_d12_2a_monotonic.csv',
        'eb1626417473a5412ae7957a9adf4d19ddb7a83cb24dc8ef93e3cdf75a95cd04'),
    'guidance:e2_figure8_nominal_dob_nmpc_monotonic.csv': ('new/stage1_eval/guidance_e2/csv/e2_figure8_nominal_dob_nmpc_monotonic.csv',
        'c605a04674ee383a56e01850a02a28dc005e014186cc08a448ffe8f57e93e97e'),
    'guidance:e2_figure8_nominal_gp_dob_nmpc_monotonic.csv': ('new/stage1_eval/guidance_e2/csv/e2_figure8_nominal_gp_dob_nmpc_monotonic.csv',
        '8d46b7288cc3b2fc50b98e8701e48d3eea5950fa6bd7a5c855509e9d336c8de1'),
    'guidance:e2_figure8_nominal_v9_fix_ws_s101_discrete.csv': ('new/stage1_eval/guidance_e2/csv/e2_figure8_nominal_v9_fix_ws_s101_discrete.csv',
        'ca29f036721afca10fff2e53e7e3e3e5a1ee0126327b7a5e6d222073304194d8'),
    'guidance:e2_figure8_nominal_v9_fix_ws_s101_monotonic.csv': ('new/stage1_eval/guidance_e2/csv/e2_figure8_nominal_v9_fix_ws_s101_monotonic.csv',
        '7c0b5c50814828c4964d6d16966ff25a5945dc0351768a4c8f0841cfa5a6a38e'),
    'guidance:e2_figure8_nominal_v9_fix_ws_s202_monotonic.csv': ('new/stage1_eval/guidance_e2/csv/e2_figure8_nominal_v9_fix_ws_s202_monotonic.csv',
        '5ce1a9af6995442a41c0a8ea923a596b9e4c7834cd7e62fef4815ca49016659d'),
    'guidance:e2_figure8_nominal_v9_fix_ws_s42_monotonic.csv': ('new/stage1_eval/guidance_e2/csv/e2_figure8_nominal_v9_fix_ws_s42_monotonic.csv',
        'c8f672f8c4b8104364e6376480b152f9fdf4e04d2a249a60c9b3e23aa604335a'),
    'guidance:e2_survey_line_negative_combination_adaptive_gp_dob_nmpc_discrete.csv': ('new/stage1_eval/guidance_e2/csv/e2_survey_line_negative_combination_adaptive_gp_dob_nmpc_discrete.csv',
        '7b361729f33c4159608c3fd68b082baf76023b625006fc7d1f1685a70c4f3ba2'),
    'guidance:e2_survey_line_negative_combination_adaptive_gp_dob_nmpc_monotonic.csv': ('new/stage1_eval/guidance_e2/csv/e2_survey_line_negative_combination_adaptive_gp_dob_nmpc_monotonic.csv',
        'de4d51cd997cd98c41beab522ceec7553ca8e4481efd47710b4f44228927c204'),
    'guidance:e2_survey_line_negative_combination_d12_2a_discrete.csv': ('new/stage1_eval/guidance_e2/csv/e2_survey_line_negative_combination_d12_2a_discrete.csv',
        '6a5825494ddf7a44d950564cec80f93a38755cbc3c728c1c8547449663e92c7c'),
    'guidance:e2_survey_line_negative_combination_d12_2a_monotonic.csv': ('new/stage1_eval/guidance_e2/csv/e2_survey_line_negative_combination_d12_2a_monotonic.csv',
        '49632807f06bb2fd48f3c2d88bda9547ad3ca7a3e0902bb06ea5172f13b8f665'),
    'guidance:e2_survey_line_negative_combination_dob_nmpc_monotonic.csv': ('new/stage1_eval/guidance_e2/csv/e2_survey_line_negative_combination_dob_nmpc_monotonic.csv',
        '2e74d63b29d4c7e3471eb26e830ced11a62f685df53042b3143a7678370a037e'),
    'guidance:e2_survey_line_negative_combination_gp_dob_nmpc_monotonic.csv': ('new/stage1_eval/guidance_e2/csv/e2_survey_line_negative_combination_gp_dob_nmpc_monotonic.csv',
        'f2ab59a5554dd05598152fcefd18faa09fa82aaa1cd9dff27b79591d53e05905'),
    'guidance:e2_survey_line_negative_combination_v9_fix_ws_s101_discrete.csv': ('new/stage1_eval/guidance_e2/csv/e2_survey_line_negative_combination_v9_fix_ws_s101_discrete.csv',
        '5bf21c33641e6c13434ab1777a49ada9801259a5cbe7cdccc22d6a6e03db3252'),
    'guidance:e2_survey_line_negative_combination_v9_fix_ws_s101_monotonic.csv': ('new/stage1_eval/guidance_e2/csv/e2_survey_line_negative_combination_v9_fix_ws_s101_monotonic.csv',
        '82ca4c72c2b077c2dc57389f9a02d579586be7e6d944cc5cc662f94c957e0ab9'),
    'guidance:e2_survey_line_negative_combination_v9_fix_ws_s202_monotonic.csv': ('new/stage1_eval/guidance_e2/csv/e2_survey_line_negative_combination_v9_fix_ws_s202_monotonic.csv',
        'cb2236df7035281cdc56ae69b0791f5395bda3e1d1f7cb9c3b7742071728efee'),
    'guidance:e2_survey_line_negative_combination_v9_fix_ws_s42_monotonic.csv': ('new/stage1_eval/guidance_e2/csv/e2_survey_line_negative_combination_v9_fix_ws_s42_monotonic.csv',
        '1f422bca0905868884cb9d77c35f42c685084fd99fd1e0579d981353150036ff'),
    'guidance:e2_survey_line_nominal_adaptive_gp_dob_nmpc_discrete.csv': ('new/stage1_eval/guidance_e2/csv/e2_survey_line_nominal_adaptive_gp_dob_nmpc_discrete.csv',
        'a003d78169e77abeeef40d4c2b556feb0ef20a1f5534b62aa755f3e53158da93'),
    'guidance:e2_survey_line_nominal_adaptive_gp_dob_nmpc_monotonic.csv': ('new/stage1_eval/guidance_e2/csv/e2_survey_line_nominal_adaptive_gp_dob_nmpc_monotonic.csv',
        '4fa7ee1092994200aaa894532f7743b39f1c6265474be7a1f2601e5dd78f9361'),
    'guidance:e2_survey_line_nominal_d12_2a_discrete.csv': ('new/stage1_eval/guidance_e2/csv/e2_survey_line_nominal_d12_2a_discrete.csv',
        '27401f0bd239e85e9372a14875f2328949e6137858c35a2d73e68be7196fe50d'),
    'guidance:e2_survey_line_nominal_d12_2a_monotonic.csv': ('new/stage1_eval/guidance_e2/csv/e2_survey_line_nominal_d12_2a_monotonic.csv',
        '3e98fa40a8a85e56a455ff04e15e79285272434b9ca496f9da93f5f080e2d530'),
    'guidance:e2_survey_line_nominal_dob_nmpc_monotonic.csv': ('new/stage1_eval/guidance_e2/csv/e2_survey_line_nominal_dob_nmpc_monotonic.csv',
        'ed5707f528f343d22ae07b0a3418d06906a2164b7f3ff6c5684589b26e8a95c0'),
    'guidance:e2_survey_line_nominal_gp_dob_nmpc_monotonic.csv': ('new/stage1_eval/guidance_e2/csv/e2_survey_line_nominal_gp_dob_nmpc_monotonic.csv',
        'a6c1a1bbd7ca4a60422b01079f440ff6be1e54bdfe134c85384ba8a51081d266'),
    'guidance:e2_survey_line_nominal_v9_fix_ws_s101_discrete.csv': ('new/stage1_eval/guidance_e2/csv/e2_survey_line_nominal_v9_fix_ws_s101_discrete.csv',
        '87d874eac8dba019b7a61dbc535beedd091cdefb2230f1bcc8b145f952731fee'),
    'guidance:e2_survey_line_nominal_v9_fix_ws_s101_monotonic.csv': ('new/stage1_eval/guidance_e2/csv/e2_survey_line_nominal_v9_fix_ws_s101_monotonic.csv',
        'd1423afe6282a126dcd486338b83be4e8509f527acfb45a5de38621887a21eac'),
    'guidance:e2_survey_line_nominal_v9_fix_ws_s202_monotonic.csv': ('new/stage1_eval/guidance_e2/csv/e2_survey_line_nominal_v9_fix_ws_s202_monotonic.csv',
        '7445a3a4bca9fe9280e8880ecf7d2787cdb0857b9eabf9f3d518d463de216412'),
    'guidance:e2_survey_line_nominal_v9_fix_ws_s42_monotonic.csv': ('new/stage1_eval/guidance_e2/csv/e2_survey_line_nominal_v9_fix_ws_s42_monotonic.csv',
        '4f04b4ae3aaa0dc219b44d675ccf8979e3743328192bf0ba00b583afba3abde8'),
    'attribution:ep_53__asym_5pct__c02.jsonl': ('new/eval_v9_fix_ws/wo_09a_ep53_attribution/traces/ep_53__asym_5pct__c02.jsonl',
        '01580d5791bc623cfd65053454879d6d0fc1d0c8033ebfe52a96a0c3ff54feae'),
    'attribution:ep_53__asym_5pct__d12_2a.jsonl': ('new/eval_v9_fix_ws/wo_09a_ep53_attribution/traces/ep_53__asym_5pct__d12_2a.jsonl',
        '57df2fdd4a647018b5220d6e3fa45e565c176eb61d976b0058c75fc81f4ca455'),
    'attribution:ep_53__asym_5pct__v9_fix_ws_s101.jsonl': ('new/eval_v9_fix_ws/wo_09a_ep53_attribution/traces/ep_53__asym_5pct__v9_fix_ws_s101.jsonl',
        '757a7bba42845ce413d395c9d3bc979e8a529aaf01c7d84b9d6c484a0af70b17'),
    'attribution:ep_53__asym_5pct__v9_fix_ws_s202.jsonl': ('new/eval_v9_fix_ws/wo_09a_ep53_attribution/traces/ep_53__asym_5pct__v9_fix_ws_s202.jsonl',
        '1d0e0266f582ed196ac059078a218659233bec529279d1ebd02cf40bf20c9d3b'),
    'attribution:ep_53__asym_5pct__v9_fix_ws_s42.jsonl': ('new/eval_v9_fix_ws/wo_09a_ep53_attribution/traces/ep_53__asym_5pct__v9_fix_ws_s42.jsonl',
        '7e4a20b6436235a9296a922476c514723c66920b68a8089aab2eb3666da63655'),
    'attribution:ep_53__asym_5pct_swapped__c02.jsonl': ('new/eval_v9_fix_ws/wo_09a_ep53_attribution/traces/ep_53__asym_5pct_swapped__c02.jsonl',
        'dfbdb10037d3449bbd4f20cf6d325aa5f4732cb5f8ee272838dccbedbe4f71ca'),
    'attribution:ep_53__asym_5pct_swapped__d12_2a.jsonl': ('new/eval_v9_fix_ws/wo_09a_ep53_attribution/traces/ep_53__asym_5pct_swapped__d12_2a.jsonl',
        '815bfd788e09b5ff2aea76e14b944c2f7dad1918f8c8fd1859cdf700275faded'),
    'attribution:ep_53__asym_5pct_swapped__v9_fix_ws_s101.jsonl': ('new/eval_v9_fix_ws/wo_09a_ep53_attribution/traces/ep_53__asym_5pct_swapped__v9_fix_ws_s101.jsonl',
        'a278d4b50dbca049d0c138776f809af1b125cd6a2988195b6aa473c6f9efae37'),
    'attribution:ep_53__asym_5pct_swapped__v9_fix_ws_s202.jsonl': ('new/eval_v9_fix_ws/wo_09a_ep53_attribution/traces/ep_53__asym_5pct_swapped__v9_fix_ws_s202.jsonl',
        'cbd5c13a1b76d1e81588c116fb29baae2fdfabcce72ac909b9ef71bbe3da8b7d'),
    'attribution:ep_53__asym_5pct_swapped__v9_fix_ws_s42.jsonl': ('new/eval_v9_fix_ws/wo_09a_ep53_attribution/traces/ep_53__asym_5pct_swapped__v9_fix_ws_s42.jsonl',
        '06b2d2ee31cb49479ff73157afb7488c7ce86b302eeb6b5c65bf4df2dfb50fe7'),
    'attribution:ep_53__combined_hw__c02.jsonl': ('new/eval_v9_fix_ws/wo_09a_ep53_attribution/traces/ep_53__combined_hw__c02.jsonl',
        '023f04e785d51d2d63bdc24f490750486c5af444358f9c6de9384d6e7c242081'),
    'attribution:ep_53__combined_hw__d12_2a.jsonl': ('new/eval_v9_fix_ws/wo_09a_ep53_attribution/traces/ep_53__combined_hw__d12_2a.jsonl',
        '98205f7de7b2bf8ef4a47060947d466bbd18cbaf3541a970116822b9a1e9a29c'),
    'attribution:ep_53__combined_hw__v9_fix_ws_s101.jsonl': ('new/eval_v9_fix_ws/wo_09a_ep53_attribution/traces/ep_53__combined_hw__v9_fix_ws_s101.jsonl',
        '638014262e1db5f7d74e4ca88700830554430a3530a8622c094d77c3b9075f1b'),
    'attribution:ep_53__combined_hw__v9_fix_ws_s202.jsonl': ('new/eval_v9_fix_ws/wo_09a_ep53_attribution/traces/ep_53__combined_hw__v9_fix_ws_s202.jsonl',
        '67cd7608ae6bc5676b5fe422cc742c7f9f9b1fb01f276c7910e09cc899e6ed48'),
    'attribution:ep_53__combined_hw__v9_fix_ws_s42.jsonl': ('new/eval_v9_fix_ws/wo_09a_ep53_attribution/traces/ep_53__combined_hw__v9_fix_ws_s42.jsonl',
        '7ea6456dcbcb29f9c43f23df6cf92bfb99dae61fca6dd363a52cb47c9e3faeec'),
    'attribution:ep_53__combined_hw_swapped__c02.jsonl': ('new/eval_v9_fix_ws/wo_09a_ep53_attribution/traces/ep_53__combined_hw_swapped__c02.jsonl',
        '2ac66145aa7223e864a8a732f5d6a1e560a40b06180b02cb9c2e66c0e384a7a7'),
    'attribution:ep_53__combined_hw_swapped__d12_2a.jsonl': ('new/eval_v9_fix_ws/wo_09a_ep53_attribution/traces/ep_53__combined_hw_swapped__d12_2a.jsonl',
        '56407eebd7a562726aa9c30f1183066780cc854d31d2ff3f366914cbdea16ee7'),
    'attribution:ep_53__combined_hw_swapped__v9_fix_ws_s101.jsonl': ('new/eval_v9_fix_ws/wo_09a_ep53_attribution/traces/ep_53__combined_hw_swapped__v9_fix_ws_s101.jsonl',
        '5fd051b88066925cf1b12c8fd2b7a0d8192042de1c2f8bc998d8f3a27b68ffef'),
    'attribution:ep_53__combined_hw_swapped__v9_fix_ws_s202.jsonl': ('new/eval_v9_fix_ws/wo_09a_ep53_attribution/traces/ep_53__combined_hw_swapped__v9_fix_ws_s202.jsonl',
        '25a9ac7dee2035ea49cea78e48462d426cff4771db1ca48142e741dfa8557878'),
    'attribution:ep_53__combined_hw_swapped__v9_fix_ws_s42.jsonl': ('new/eval_v9_fix_ws/wo_09a_ep53_attribution/traces/ep_53__combined_hw_swapped__v9_fix_ws_s42.jsonl',
        'ead39d9ddb7e2b1f6dc476513999092872887f15f58f2efb1f97857b6adaa45e'),
    'attribution:ep_53__ideal__c02.jsonl': ('new/eval_v9_fix_ws/wo_09a_ep53_attribution/traces/ep_53__ideal__c02.jsonl',
        '13055ebab3313fe3cada211f81bebfff4ec96586b05d44c1dd6137b961719bf4'),
    'attribution:ep_53__ideal__d12_2a.jsonl': ('new/eval_v9_fix_ws/wo_09a_ep53_attribution/traces/ep_53__ideal__d12_2a.jsonl',
        '51ccef8cea87d994c7f9a3820874acec854e83b2f970c96e239c0fea73e38d5c'),
    'attribution:ep_53__ideal__v9_fix_ws_s101.jsonl': ('new/eval_v9_fix_ws/wo_09a_ep53_attribution/traces/ep_53__ideal__v9_fix_ws_s101.jsonl',
        'ff1c10a8915b3f67c31cde4c5373acd01963fd8028b9238822f05b1f112f27bb'),
    'attribution:ep_53__ideal__v9_fix_ws_s202.jsonl': ('new/eval_v9_fix_ws/wo_09a_ep53_attribution/traces/ep_53__ideal__v9_fix_ws_s202.jsonl',
        '709116c9eb89c5499a85e571b0fce48d2047a27f5f3202b9ffede653e81bae5a'),
    'attribution:ep_53__ideal__v9_fix_ws_s42.jsonl': ('new/eval_v9_fix_ws/wo_09a_ep53_attribution/traces/ep_53__ideal__v9_fix_ws_s42.jsonl',
        'd33c9d60f3e533278659b9c2276c605499003a6e37ac811d308362e914745379'),
    'attribution:ep_53__lag100_odom1__c02.jsonl': ('new/eval_v9_fix_ws/wo_09a_ep53_attribution/traces/ep_53__lag100_odom1__c02.jsonl',
        '54b32f9704d921db889146478e04efa8d8b9e76e9b45af55434bade078ef14b9'),
    'attribution:ep_53__lag100_odom1__d12_2a.jsonl': ('new/eval_v9_fix_ws/wo_09a_ep53_attribution/traces/ep_53__lag100_odom1__d12_2a.jsonl',
        'f455dc4c1b07c6658d9dc3941b584bf34a7e545d5e615ca26762681b05591210'),
    'attribution:ep_53__lag100_odom1__v9_fix_ws_s101.jsonl': ('new/eval_v9_fix_ws/wo_09a_ep53_attribution/traces/ep_53__lag100_odom1__v9_fix_ws_s101.jsonl',
        'c988a0c60829c19133f26ac846a52738444addb09aa54f917df2361e5187f781'),
    'attribution:ep_53__lag100_odom1__v9_fix_ws_s202.jsonl': ('new/eval_v9_fix_ws/wo_09a_ep53_attribution/traces/ep_53__lag100_odom1__v9_fix_ws_s202.jsonl',
        'efffc050baaddea99ea8daffb405f5564dce80f9c4c08fd7c5716e7d13a0e64a'),
    'attribution:ep_53__lag100_odom1__v9_fix_ws_s42.jsonl': ('new/eval_v9_fix_ws/wo_09a_ep53_attribution/traces/ep_53__lag100_odom1__v9_fix_ws_s42.jsonl',
        '2284eddae3fd777e8098d65e6c69010da5682e86667175115bb79f1e22dca3e7'),
    'attribution:ep_53__lag_100ms__c02.jsonl': ('new/eval_v9_fix_ws/wo_09a_ep53_attribution/traces/ep_53__lag_100ms__c02.jsonl',
        '03a1919bc4c88ebd169f6f74486dc6aa246b620fbec6d66c9aae904dcf9a63d3'),
    'attribution:ep_53__lag_100ms__d12_2a.jsonl': ('new/eval_v9_fix_ws/wo_09a_ep53_attribution/traces/ep_53__lag_100ms__d12_2a.jsonl',
        'c2212f7a89ff883d61c6c78b8329f36a149b861a4fb0a56e93e7fb8ed58a6728'),
    'attribution:ep_53__lag_100ms__v9_fix_ws_s101.jsonl': ('new/eval_v9_fix_ws/wo_09a_ep53_attribution/traces/ep_53__lag_100ms__v9_fix_ws_s101.jsonl',
        '16969b1b0aa6c5c51a4d53145c89e981fbdd18c765400b3aebf2e6e660ee39c6'),
    'attribution:ep_53__lag_100ms__v9_fix_ws_s202.jsonl': ('new/eval_v9_fix_ws/wo_09a_ep53_attribution/traces/ep_53__lag_100ms__v9_fix_ws_s202.jsonl',
        '66d6c2af853f5212ebdbe7d26729077a5c6917bf9b07adf5857c2e5c1ebdf149'),
    'attribution:ep_53__lag_100ms__v9_fix_ws_s42.jsonl': ('new/eval_v9_fix_ws/wo_09a_ep53_attribution/traces/ep_53__lag_100ms__v9_fix_ws_s42.jsonl',
        '53daa193b1cb5f3f6734a1a014412055f207ecb8f1c2d4d799be2b04bbf736c9'),
    'attribution:ep_53__mask_all_residuals__v9_fix_ws_s42.jsonl': ('new/eval_v9_fix_ws/wo_09a_ep53_attribution/traces/ep_53__mask_all_residuals__v9_fix_ws_s42.jsonl',
        '98205f7de7b2bf8ef4a47060947d466bbd18cbaf3541a970116822b9a1e9a29c'),
    'attribution:ep_53__mask_heading__v9_fix_ws_s42.jsonl': ('new/eval_v9_fix_ws/wo_09a_ep53_attribution/traces/ep_53__mask_heading__v9_fix_ws_s42.jsonl',
        'c839448c6a18e5610eb7cefad124e6d3d40346cb0af062b332d05128bc493cae'),
    'attribution:ep_53__mask_lateral__v9_fix_ws_s42.jsonl': ('new/eval_v9_fix_ws/wo_09a_ep53_attribution/traces/ep_53__mask_lateral__v9_fix_ws_s42.jsonl',
        'a8e4413d3f57adb1b99087a8c9eb5dc62ab1e0fb0bf6a19e211f4f3fbda675bd'),
    'attribution:ep_53__mask_lead__v9_fix_ws_s42.jsonl': ('new/eval_v9_fix_ws/wo_09a_ep53_attribution/traces/ep_53__mask_lead__v9_fix_ws_s42.jsonl',
        '4365b28cf433da784b0be130a87a4e40ec7a3cb535c409fbb74501194269e250'),
    'attribution:ep_53__mask_yaw_rate__v9_fix_ws_s42.jsonl': ('new/eval_v9_fix_ws/wo_09a_ep53_attribution/traces/ep_53__mask_yaw_rate__v9_fix_ws_s42.jsonl',
        '7ea6456dcbcb29f9c43f23df6cf92bfb99dae61fca6dd363a52cb47c9e3faeec'),
    'attribution:ep_53__odom_delay_1tick__c02.jsonl': ('new/eval_v9_fix_ws/wo_09a_ep53_attribution/traces/ep_53__odom_delay_1tick__c02.jsonl',
        '5b4bcac94b551431b66bcd4c75531ea90d806269c769dbf447a3b4b47d73835f'),
    'attribution:ep_53__odom_delay_1tick__d12_2a.jsonl': ('new/eval_v9_fix_ws/wo_09a_ep53_attribution/traces/ep_53__odom_delay_1tick__d12_2a.jsonl',
        'cf4b59dc764e6e1e27572d89e258243788d48a531db669078ce5bca587eff439'),
    'attribution:ep_53__odom_delay_1tick__v9_fix_ws_s101.jsonl': ('new/eval_v9_fix_ws/wo_09a_ep53_attribution/traces/ep_53__odom_delay_1tick__v9_fix_ws_s101.jsonl',
        'd1494281b86f27def56851f3cd7db379635cd90feaa5a75a05b40f6dc1d1ee81'),
    'attribution:ep_53__odom_delay_1tick__v9_fix_ws_s202.jsonl': ('new/eval_v9_fix_ws/wo_09a_ep53_attribution/traces/ep_53__odom_delay_1tick__v9_fix_ws_s202.jsonl',
        'a4eb8bb2d7d9d1bdb51e966eeb3cb4e86b9c0780a6c80ae9d7ae2197cadb02cc'),
    'attribution:ep_53__odom_delay_1tick__v9_fix_ws_s42.jsonl': ('new/eval_v9_fix_ws/wo_09a_ep53_attribution/traces/ep_53__odom_delay_1tick__v9_fix_ws_s42.jsonl',
        'ed2d18be87c3b1a7940728eec53260bbe73dc067b7ae292edbe0cfe92a300af9'),
    'attribution:ep_53_mirror__asym_5pct__c02.jsonl': ('new/eval_v9_fix_ws/wo_09a_ep53_attribution/traces/ep_53_mirror__asym_5pct__c02.jsonl',
        '672474c686b3bd46d18e8b0239172a40021843af0fd748959fe81efcf8038a58'),
    'attribution:ep_53_mirror__asym_5pct__d12_2a.jsonl': ('new/eval_v9_fix_ws/wo_09a_ep53_attribution/traces/ep_53_mirror__asym_5pct__d12_2a.jsonl',
        '845d122d4c9d2d19a0521e90cec1d4b1a03bd3335aa3a7bf05638d5b42801f46'),
    'attribution:ep_53_mirror__asym_5pct__v9_fix_ws_s101.jsonl': ('new/eval_v9_fix_ws/wo_09a_ep53_attribution/traces/ep_53_mirror__asym_5pct__v9_fix_ws_s101.jsonl',
        '8d67ce0287d898bec329ec4d5902b114e32fc9873ef59b67c09573e107c6435e'),
    'attribution:ep_53_mirror__asym_5pct__v9_fix_ws_s202.jsonl': ('new/eval_v9_fix_ws/wo_09a_ep53_attribution/traces/ep_53_mirror__asym_5pct__v9_fix_ws_s202.jsonl',
        'c2918fec431cd4055dd322638de9bcc91b71d44152fa68c51971a78ce1357392'),
    'attribution:ep_53_mirror__asym_5pct__v9_fix_ws_s42.jsonl': ('new/eval_v9_fix_ws/wo_09a_ep53_attribution/traces/ep_53_mirror__asym_5pct__v9_fix_ws_s42.jsonl',
        '5f986e31c6fbb432a02d5f6dae23980e3b2b0ada762e7a82471186de784eb92e'),
    'attribution:ep_53_mirror__asym_5pct_swapped__c02.jsonl': ('new/eval_v9_fix_ws/wo_09a_ep53_attribution/traces/ep_53_mirror__asym_5pct_swapped__c02.jsonl',
        '61c8367ceb3ea9caa99302d47f324f547514d09a635f1c070c5d00d947fe8e85'),
    'attribution:ep_53_mirror__asym_5pct_swapped__d12_2a.jsonl': ('new/eval_v9_fix_ws/wo_09a_ep53_attribution/traces/ep_53_mirror__asym_5pct_swapped__d12_2a.jsonl',
        '4ca1def94301075e15be9dc2383b012cdf316b5ed16edf4b4e98694f94d3e343'),
    'attribution:ep_53_mirror__asym_5pct_swapped__v9_fix_ws_s101.jsonl': ('new/eval_v9_fix_ws/wo_09a_ep53_attribution/traces/ep_53_mirror__asym_5pct_swapped__v9_fix_ws_s101.jsonl',
        '6385201b5afeca8acf1e8a4e2f1bd953c512f8d747857e52c7de7d0a42b8a787'),
    'attribution:ep_53_mirror__asym_5pct_swapped__v9_fix_ws_s202.jsonl': ('new/eval_v9_fix_ws/wo_09a_ep53_attribution/traces/ep_53_mirror__asym_5pct_swapped__v9_fix_ws_s202.jsonl',
        '38c5214cdda77b3619affbc2dfb9a8771599add40502e110d911bc82e0577d2f'),
    'attribution:ep_53_mirror__asym_5pct_swapped__v9_fix_ws_s42.jsonl': ('new/eval_v9_fix_ws/wo_09a_ep53_attribution/traces/ep_53_mirror__asym_5pct_swapped__v9_fix_ws_s42.jsonl',
        '58ad4cf5c4a2a9d4b0dc00cda8f22b624dee39d81004d3371780fe02b8a64b57'),
    'attribution:ep_53_mirror__combined_hw__c02.jsonl': ('new/eval_v9_fix_ws/wo_09a_ep53_attribution/traces/ep_53_mirror__combined_hw__c02.jsonl',
        'e3c676c4baf4ca39cdbc7e74bcf47942203dcaaec68709055b71e5aa22919082'),
    'attribution:ep_53_mirror__combined_hw__d12_2a.jsonl': ('new/eval_v9_fix_ws/wo_09a_ep53_attribution/traces/ep_53_mirror__combined_hw__d12_2a.jsonl',
        'e962306e2fae71bb86433c5b81e360c3efdc19214733d73a3b57f5e173c7b9ff'),
    'attribution:ep_53_mirror__combined_hw__v9_fix_ws_s101.jsonl': ('new/eval_v9_fix_ws/wo_09a_ep53_attribution/traces/ep_53_mirror__combined_hw__v9_fix_ws_s101.jsonl',
        '2522c05731855242936edec48adea52d249ca62f780601e82e212ce6b9a5eb37'),
    'attribution:ep_53_mirror__combined_hw__v9_fix_ws_s202.jsonl': ('new/eval_v9_fix_ws/wo_09a_ep53_attribution/traces/ep_53_mirror__combined_hw__v9_fix_ws_s202.jsonl',
        'ee9c7dd1633e31c445d256c3dff07c09ddedc1d272e707233da0453d8a97e7e5'),
    'attribution:ep_53_mirror__combined_hw__v9_fix_ws_s42.jsonl': ('new/eval_v9_fix_ws/wo_09a_ep53_attribution/traces/ep_53_mirror__combined_hw__v9_fix_ws_s42.jsonl',
        '7d09ab48396d7bf176116ba96a3c0850d1d665dc3da36a4cc97306acd73a31af'),
    'attribution:ep_53_mirror__combined_hw_swapped__c02.jsonl': ('new/eval_v9_fix_ws/wo_09a_ep53_attribution/traces/ep_53_mirror__combined_hw_swapped__c02.jsonl',
        'e640c795a61fe4fa8d06efde7c40805f6f89192a0f064e0e3d4d8d7e50128a1f'),
    'attribution:ep_53_mirror__combined_hw_swapped__d12_2a.jsonl': ('new/eval_v9_fix_ws/wo_09a_ep53_attribution/traces/ep_53_mirror__combined_hw_swapped__d12_2a.jsonl',
        'a56f39293cf231cf56be53f41c0a7fed81d96c92753b30643d7d9c68ab96dc04'),
    'attribution:ep_53_mirror__combined_hw_swapped__v9_fix_ws_s101.jsonl': ('new/eval_v9_fix_ws/wo_09a_ep53_attribution/traces/ep_53_mirror__combined_hw_swapped__v9_fix_ws_s101.jsonl',
        'b31e5d9d88b1a7241824dc2d45a0b663dd47a33e4c10fb5991c390fe259ebcbb'),
    'attribution:ep_53_mirror__combined_hw_swapped__v9_fix_ws_s202.jsonl': ('new/eval_v9_fix_ws/wo_09a_ep53_attribution/traces/ep_53_mirror__combined_hw_swapped__v9_fix_ws_s202.jsonl',
        '787fc6307d3eaa5d0e36c3782c82b85b8553aa347ef676efbcf27361855784c5'),
    'attribution:ep_53_mirror__combined_hw_swapped__v9_fix_ws_s42.jsonl': ('new/eval_v9_fix_ws/wo_09a_ep53_attribution/traces/ep_53_mirror__combined_hw_swapped__v9_fix_ws_s42.jsonl',
        '301434bbe3f8da1f90f82d02f3194f27afb7de6709ebdad240a0a79134f8a613'),
    'attribution:ep_53_mirror__ideal__c02.jsonl': ('new/eval_v9_fix_ws/wo_09a_ep53_attribution/traces/ep_53_mirror__ideal__c02.jsonl',
        '8407d65ac085a751ed607afb7226fff5e2d0ca325a37003e5d5d1a93bb98771b'),
    'attribution:ep_53_mirror__ideal__d12_2a.jsonl': ('new/eval_v9_fix_ws/wo_09a_ep53_attribution/traces/ep_53_mirror__ideal__d12_2a.jsonl',
        '3dcea95fe7c1760f4dc6695c79e015be6359450e05c3878015f2021e99107956'),
    'attribution:ep_53_mirror__ideal__v9_fix_ws_s101.jsonl': ('new/eval_v9_fix_ws/wo_09a_ep53_attribution/traces/ep_53_mirror__ideal__v9_fix_ws_s101.jsonl',
        'b5ef1cc1abd0d233cbe681a119791614c63b6c6a66b5f907566f067cf50de564'),
    'attribution:ep_53_mirror__ideal__v9_fix_ws_s202.jsonl': ('new/eval_v9_fix_ws/wo_09a_ep53_attribution/traces/ep_53_mirror__ideal__v9_fix_ws_s202.jsonl',
        'a41663186672166d5ef03a8287ecc2f7b3e65b2e11a874e3e0fd49f5c66fdb0b'),
    'attribution:ep_53_mirror__ideal__v9_fix_ws_s42.jsonl': ('new/eval_v9_fix_ws/wo_09a_ep53_attribution/traces/ep_53_mirror__ideal__v9_fix_ws_s42.jsonl',
        'd6e18d39e704d8c6dd7dd5b6c66cfb36f4c84a5df14ad2abf8b850e27ed06860'),
    'attribution:ep_53_mirror__lag100_odom1__c02.jsonl': ('new/eval_v9_fix_ws/wo_09a_ep53_attribution/traces/ep_53_mirror__lag100_odom1__c02.jsonl',
        '6f54e430748694f1502755c8cb64df73815df07371f490e1e50b597cb08e4372'),
    'attribution:ep_53_mirror__lag100_odom1__d12_2a.jsonl': ('new/eval_v9_fix_ws/wo_09a_ep53_attribution/traces/ep_53_mirror__lag100_odom1__d12_2a.jsonl',
        '2722ae31b9308193a93b5b014904fc7d89e8be29d2691c4d23c53fefa862d55e'),
    'attribution:ep_53_mirror__lag100_odom1__v9_fix_ws_s101.jsonl': ('new/eval_v9_fix_ws/wo_09a_ep53_attribution/traces/ep_53_mirror__lag100_odom1__v9_fix_ws_s101.jsonl',
        '8a0847af9557dd72b9b1dd87630b9645ad1b6f01909b84bf420f47afd1e3b44b'),
    'attribution:ep_53_mirror__lag100_odom1__v9_fix_ws_s202.jsonl': ('new/eval_v9_fix_ws/wo_09a_ep53_attribution/traces/ep_53_mirror__lag100_odom1__v9_fix_ws_s202.jsonl',
        'bc04062e64a0db26d5833ca8411d5d6825d2cf556f48c309723ca584081c4448'),
    'attribution:ep_53_mirror__lag100_odom1__v9_fix_ws_s42.jsonl': ('new/eval_v9_fix_ws/wo_09a_ep53_attribution/traces/ep_53_mirror__lag100_odom1__v9_fix_ws_s42.jsonl',
        'c2d51bee4a3164adfbe9576f1b7e0c28434e10a5ab9c7778bcbc82ed114fb627'),
    'attribution:ep_53_mirror__lag_100ms__c02.jsonl': ('new/eval_v9_fix_ws/wo_09a_ep53_attribution/traces/ep_53_mirror__lag_100ms__c02.jsonl',
        '42106b4e5bb026c64f57f2921fdf423bdc436c650e9862dbf05de88a38fc76ac'),
    'attribution:ep_53_mirror__lag_100ms__d12_2a.jsonl': ('new/eval_v9_fix_ws/wo_09a_ep53_attribution/traces/ep_53_mirror__lag_100ms__d12_2a.jsonl',
        '207bc8ec3386a46de5c5671a66ae193ac58b3faf2a8ab357de4a6368f891286a'),
    'attribution:ep_53_mirror__lag_100ms__v9_fix_ws_s101.jsonl': ('new/eval_v9_fix_ws/wo_09a_ep53_attribution/traces/ep_53_mirror__lag_100ms__v9_fix_ws_s101.jsonl',
        'd1ffca916a5295441ba1f6b16ca919416dcf85c9e6ed13faf93c51a8873ae573'),
    'attribution:ep_53_mirror__lag_100ms__v9_fix_ws_s202.jsonl': ('new/eval_v9_fix_ws/wo_09a_ep53_attribution/traces/ep_53_mirror__lag_100ms__v9_fix_ws_s202.jsonl',
        'c2c51af6739f37e93a9be9744fabf82ea0f53d73ca7f51db9c0de42283ba5231'),
    'attribution:ep_53_mirror__lag_100ms__v9_fix_ws_s42.jsonl': ('new/eval_v9_fix_ws/wo_09a_ep53_attribution/traces/ep_53_mirror__lag_100ms__v9_fix_ws_s42.jsonl',
        'a492335e6f5ba7b34e68627f81608a5940f965e555a5a9df00726150b5e1d11a'),
    'attribution:ep_53_mirror__mask_all_residuals__v9_fix_ws_s42.jsonl': ('new/eval_v9_fix_ws/wo_09a_ep53_attribution/traces/ep_53_mirror__mask_all_residuals__v9_fix_ws_s42.jsonl',
        'a56f39293cf231cf56be53f41c0a7fed81d96c92753b30643d7d9c68ab96dc04'),
    'attribution:ep_53_mirror__mask_heading__v9_fix_ws_s42.jsonl': ('new/eval_v9_fix_ws/wo_09a_ep53_attribution/traces/ep_53_mirror__mask_heading__v9_fix_ws_s42.jsonl',
        '265e419735a88345a11fae0867978fc3351c930323a71d1c1488ee816f306fdd'),
    'attribution:ep_53_mirror__mask_lateral__v9_fix_ws_s42.jsonl': ('new/eval_v9_fix_ws/wo_09a_ep53_attribution/traces/ep_53_mirror__mask_lateral__v9_fix_ws_s42.jsonl',
        '7b258c7a7b5242011d205c94a8a48cbab854b683b26621d1aa607542c9ce36fd'),
    'attribution:ep_53_mirror__mask_lead__v9_fix_ws_s42.jsonl': ('new/eval_v9_fix_ws/wo_09a_ep53_attribution/traces/ep_53_mirror__mask_lead__v9_fix_ws_s42.jsonl',
        '17e73320bb73c5f6528f18edd1bc7c07eb988c75a9856a1a2a3aad9443fd15b7'),
    'attribution:ep_53_mirror__mask_yaw_rate__v9_fix_ws_s42.jsonl': ('new/eval_v9_fix_ws/wo_09a_ep53_attribution/traces/ep_53_mirror__mask_yaw_rate__v9_fix_ws_s42.jsonl',
        '301434bbe3f8da1f90f82d02f3194f27afb7de6709ebdad240a0a79134f8a613'),
    'attribution:ep_53_mirror__odom_delay_1tick__c02.jsonl': ('new/eval_v9_fix_ws/wo_09a_ep53_attribution/traces/ep_53_mirror__odom_delay_1tick__c02.jsonl',
        'bf48c26e906f98ee23be0e237691fb0ed627225e7bdb69c1986a0621884ce7a1'),
    'attribution:ep_53_mirror__odom_delay_1tick__d12_2a.jsonl': ('new/eval_v9_fix_ws/wo_09a_ep53_attribution/traces/ep_53_mirror__odom_delay_1tick__d12_2a.jsonl',
        '6a97c1ed7c37c488826c97564235268163656ce7bc0b6a9b09973e5c3688e949'),
    'attribution:ep_53_mirror__odom_delay_1tick__v9_fix_ws_s101.jsonl': ('new/eval_v9_fix_ws/wo_09a_ep53_attribution/traces/ep_53_mirror__odom_delay_1tick__v9_fix_ws_s101.jsonl',
        '49e585262aad54c6ea88197182ee2836e4e93de840d86031c6c248875a198bee'),
    'attribution:ep_53_mirror__odom_delay_1tick__v9_fix_ws_s202.jsonl': ('new/eval_v9_fix_ws/wo_09a_ep53_attribution/traces/ep_53_mirror__odom_delay_1tick__v9_fix_ws_s202.jsonl',
        '1d995ba46942081f560a7ded8000421db79357e25643c0fb2d375e51bd0900c8'),
    'attribution:ep_53_mirror__odom_delay_1tick__v9_fix_ws_s42.jsonl': ('new/eval_v9_fix_ws/wo_09a_ep53_attribution/traces/ep_53_mirror__odom_delay_1tick__v9_fix_ws_s42.jsonl',
        '01a377ecf63c7ecdf2fd900feab8e560783ced35ff7eba44dfa11c3431e4c4be'),
}

OKABE_ITO = ("#0072B2", "#D55E00", "#009E73", "#CC79A7", "#56B4E9", "#E69F00", "#000000", "#F0E442")
ADAPTIVE = "c02"
PRIOR = "d12_2a"
MEAN = "frozen_v9_2a"
MEDIUM = "v9_h2400_s42"
SEEDS = ("v9_fix_ws_s101", "v9_fix_ws_s202", "v9_fix_ws_s42")
LOCKED = SEEDS[0]
PROPOSED = "v9_fix_ws_mean3"
LEGACY = ("tuned_los_pid", "nominal_nmpc", "gp_z2_only", "dob_nmpc", "gp_dob_nmpc", "gp_dob_ppo_v8_smooth")
HELDOUT = (*LEGACY, ADAPTIVE, PRIOR, MEAN, PROPOSED)
CORE = (ADAPTIVE, PRIOR, MEAN, PROPOSED)
SWITCH = ("dob_nmpc", "gp_dob_nmpc", ADAPTIVE, PRIOR, PROPOSED)
ROS = ("gp_dob_nmpc", "adaptive_gp_dob_nmpc", PRIOR, LOCKED)
RMSE = "cross_track_rmse_m"
PEAK = "cross_track_max_m"
EFFORT = "energy_per_meter_speed_norm"
PROGRESS = "along_track_progress_m"
DURATION = "cte_exceed_s_030"


@dataclass(frozen=True)
class Series:
    name: str
    color: str
    marker: str
    linestyle: str = "-"


SERIES = {
    PROPOSED: Series("Proposed (3 seeds)", OKABE_ITO[0], "o"),
    LOCKED: Series("Proposed (locked)", OKABE_ITO[0], "o"),
    SEEDS[1]: Series("Seed 2", OKABE_ITO[0], "s", "--"),
    SEEDS[2]: Series("Seed 3", OKABE_ITO[0], "^", ":"),
    PRIOR: Series("Analytic Prior", OKABE_ITO[1], "s", "--"),
    MEAN: Series("Mean-Objective Policy", OKABE_ITO[3], "D", ":"),
    MEDIUM: Series("Medium-Hinge Policy", OKABE_ITO[5], "P", "--"),
    "v9_h4800_s42": Series("Strong-Hinge Policy", OKABE_ITO[4], "v", ":"),
    ADAPTIVE: Series("Adaptive GP-ESO", OKABE_ITO[2], "^", "-."),
    "gp_dob_nmpc": Series("Static GP-ESO", OKABE_ITO[5], "P", ":"),
    "dob_nmpc": Series("ESO-NMPC", OKABE_ITO[6], "v", "--"),
    "gp_z2_only": Series("GP-NMPC", OKABE_ITO[4], "X", "--"),
    "tuned_los_pid": Series("Tuned ILOS+PID", OKABE_ITO[6], "x", ":"),
    "nominal_nmpc": Series("Nominal NMPC", OKABE_ITO[5], "+", "-."),
    "gp_dob_ppo_v8_smooth": Series("Thrust-Bias RL", OKABE_ITO[4], "d", "-."),
}
SERIES["adaptive_gp_dob_nmpc"] = SERIES[ADAPTIVE]
SERIES["d12_analytic"] = SERIES[PRIOR]
PROFILES = {
    "manifest": "In-Distribution", "nominal": "Nominal", "negative_combination": "Sign-Reversed",
    "M1_heavy_damped": "Heavy-Damped", "M2_light_underdamped": "Light-Underdamped",
    "M3_cross_coupled": "Cross-Coupled", "pooled": "Pooled",
}
DIRECTIONS = {
    "manifest → negative_combination": "In-Dist. to Sign-Rev.",
    "negative_combination → manifest": "Sign-Rev. to In-Dist.", "pooled": "Pooled",
}
REGIMES = {
    "R0_clean": "Undisturbed", "R1_wrench_mod": "Moderate Wrench", "R2_wrench_strong": "Strong Wrench",
    "R3_noise_rtk": "Positioning Noise", "R4_combined_nominal": "Nominal Combined",
    "R5_combined_harsh": "Harsh Combined",
}
UNSEEN_DISTURBANCES = {
    "U1_rotating_current": "Rotating Current", "U2_midturn_gust": "Mid-Turn Gust",
    "U3_gust_rtk": "Gust + Degraded RTK",
}
FAMILIES = {
    "hairpin_uturn": "Hairpin U-Turn", "variable_scurve": "Variable S-Curve",
    "survey_lawnmower": "Survey Lawnmower", "chicane_slalom": "Chicane Slalom",
}
COURSES = {"figure8": "Figure-8", "survey_line": "Survey Line"}
HARDWARE = {
    "ideal": "Ideal", "asym_5pct": "Thrust Asym. (±5%)", "asym_10pct": "Thrust Asym. (±10%)",
    "lag_100ms": "Actuator Lag (100 ms)", "lag_200ms": "Actuator Lag (200 ms)",
    "odom_delay_1tick": "Odom. Delay (200 ms)", "combined_hw": "Combined Non-Ideality",
}
MASKS = {
    "mask_heading": "Mask Heading", "mask_lateral": "Mask Lateral",
    "mask_yaw_rate": "Mask Yaw-Rate", "mask_lead": "Mask Lead", "mask_all_residuals": "Mask All Residuals",
}
PROBES = {
    "c02": "Adaptive GP-ESO", "oracle_beta_c02": "Oracle Trust Gate", "A33": "Crab-Angle Gain",
    "A-kappa2": "Crab + Curvature", "B06": "ESO Horizon Decay", "lead-01": "Lead-Time Sweep",
    "D01": "Unconstrained Combo", "D12": "Locked Analytic Prior",
}
ORIENTATIONS = {"ep_53": "Original", "ep_53_mirror": "Mirrored"}
FACTORS = {
    "ideal": "Ideal", "asym_5pct": "Thrust Asym. (±5%)", "asym_5pct_swapped": "Thrust Asym. (swapped)",
    "lag_100ms": "Actuator Lag (100 ms)", "odom_delay_1tick": "Odom. Delay (200 ms)",
    "lag100_odom1": "Lag + Odom. Delay", "combined_hw": "Combined",
    "combined_hw_swapped": "Combined (swapped)",
}


def name(arm: str, *, seeds: bool = False) -> str:
    if seeds and arm in SEEDS:
        return f"Seed {SEEDS.index(arm) + 1}"
    return SERIES[arm].name


def require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def checked_bytes(path: Path, digest: str) -> bytes:
    payload = path.read_bytes()
    actual = hashlib.sha256(payload).hexdigest()
    require(actual == digest, f"SHA-256 mismatch for {path}: {actual} != {digest}")
    return payload


def frozen_path(key: str) -> Path:
    root, relative = SOURCES[key][0].split("/", 1)
    return ROOTS[root] / relative


def frozen_bytes(key: str) -> bytes:
    return checked_bytes(frozen_path(key), SOURCES[key][1])


def close(actual, expected, context: str) -> None:
    np.testing.assert_allclose(actual, expected, rtol=0, atol=1e-9, err_msg=context)


def rows_for(rows, arm, **scope):
    aliases = {PROPOSED: SEEDS, ADAPTIVE: (ADAPTIVE, "adaptive_gp_dob_nmpc")}
    return [r for r in rows if r["arm"] in aliases.get(arm, (arm,))
            and all(r[key] == value for key, value in scope.items())]


def observation(rows, field) -> np.ndarray:
    values = np.array([r[field] for r in rows], dtype=float)
    require(values.size > 0 and np.isfinite(values).all(), f"Invalid observations for {field}")
    return values


def pooled_rms(rows) -> float:
    return float(np.sqrt(np.average(observation(rows, RMSE) ** 2, weights=observation(rows, "ticks_executed"))))


def rmse_interval(rows, reference, bootstrap, *, cluster_count=None) -> dict:
    """Resample paired episode clusters, weighting each matched case equally."""
    from audit_v9_scorecard import case_key

    reference_by_key = {case_key(row): row[RMSE] for row in reference}
    policies = {}
    for row in rows:
        policies.setdefault(case_key(row), []).append(row[RMSE])
    require(set(policies) == set(reference_by_key) and len(reference) == len(reference_by_key),
            "Unmatched RMSE contrast")
    require(len({len(group) for group in policies.values()}) == 1, "Unequal seed coverage")
    clusters = {}
    for key, values in sorted(policies.items()):
        clusters.setdefault(key[2], []).append(1000 * (mean(values) - reference_by_key[key]))
    ordered = [clusters[key] for key in sorted(clusters)]
    n = len(ordered)
    require(n == (cluster_count or bootstrap["clusters"]), "Unexpected number of episode clusters")
    sums = np.array([sum(group) for group in ordered])
    counts = np.array([len(group) for group in ordered])
    draws = np.random.default_rng(bootstrap["seed"]).integers(n, size=(bootstrap["n_boot"], n))
    sampled = sums[draws].sum(axis=1) / counts[draws].sum(axis=1)
    return {
        "mean_difference_mm": sums.sum() / counts.sum(),
        "ci95_mm": np.percentile(sampled, (2.5, 97.5)),
        "improved_clusters": int((sums < 0).sum()),
        "clusters": n,
    }


def _reconcile_scorecard(data, key, progress):
    from acceptance_metrics import MissionAcceptanceSpec, path_completion_fraction
    import eval_v9_wo5_heldout as wo5

    doc = data[key]
    rows = data[progress]
    require(doc["progress"]["sha256"] == SOURCES[progress][1], f"{key} progress receipt mismatch")
    families = tuple(doc["route_families"])
    if families:
        lengths = {g["route"]: g["arc_length_m"] for g in doc["reference_geometry"]}
        for row in rows:
            row["path_completion_fraction"] = path_completion_fraction(row[PROGRESS], lengths[row["episode_name"]])
    orig_primary, orig_mean3 = wo5.PRIMARY, wo5.MEAN3
    try:
        wo5.PRIMARY, wo5.MEAN3 = SEEDS, PROPOSED
        regenerated = wo5.summarize(rows, tuple(a for a in doc["arms"] if a != PROPOSED),
                                    doc["paired_cases_per_arm"], families=families,
                                    spec=MissionAcceptanceSpec(**doc["acceptance_spec"]))
    finally:
        wo5.PRIMARY, wo5.MEAN3 = orig_primary, orig_mean3
    # The archive builder uses fixed sorted case ordering and fixed cluster draws.
    for field, value in regenerated.items():
        require(doc[field] == value, f"{key}: recomputed {field} differs from scorecard")


def _reconcile_switching(data):
    from eval_post_audit_switching_guidance import _switch_group

    doc, traces, rows = (data[k] for k in ("stage1a_switching", "switching_traces", "switching_progress"))
    protocol = doc["protocol"]
    require(protocol == traces["protocol"] and doc["unified_archive_parity_passed"], "Switching parity failed")
    require(len(rows) == doc["rollouts"] == 504 and len(doc["groups"]) == 96 and len(traces["traces"]) == 48,
            "Switching panel size mismatch")
    identities = {(r["arm"], r["episode_name"], r["profile"], r["target"], r["regime"]) for r in rows}
    require(len(identities) == len(rows), "Duplicate switching cases")
    for group in doc["groups"]:
        chosen = [r for r in rows_for(rows, group["arm"])
                  if group["direction"] in ("pooled", f'{r["profile"]} → {r["target"]}')
                  and group["regime"] in ("pooled", r["regime"])]
        require(_switch_group(chosen, protocol["dt_s"], protocol["switch_tick"], protocol["ticks"]) ==
                {k: v for k, v in group.items() if k not in ("arm", "direction", "regime")},
                "Switching summary differs from progress")
    for trace in traces["traces"]:
        chosen = [r for r in rows_for(rows, trace["arm"], regime=trace["regime"])
                  if f'{r["profile"]} → {r["target"]}' == trace["direction"]]
        require(len(chosen) == trace["expected_rollouts"] == trace["rollouts"], "Missing switching trace")
        close(trace["t_s"], np.arange(protocol["ticks"]) * protocol["dt_s"], "Switching time base")
        for field in ("cte_m", "beta_gp"):
            series = [r["trace"][field] for r in chosen]
            if series[0][0] is None:
                require(all(v is None for row in series for v in row) and all(v is None for v in trace[field]),
                        "Unexpected adaptive gate observations")
            else:
                close(np.mean(series, axis=0), trace[field], "Switching trace")


def guidance_csv(data, case):
    return data["guidance:" + Path(case["csv"]).name]


def _reconcile_guidance(data):
    doc = data["stage1a_guidance"]
    cases = doc["cases"]
    require(len(cases) == doc["rollouts"] == 40, "Crossing case count mismatch")
    ids = {(r["course"], r["profile"], r["arm"], r["mode"]) for r in cases}
    require(len(ids) == len(cases), "Duplicate crossing cases")
    require({Path(c["csv"]).name for c in cases} == {k.split(":", 1)[1] for k in data if k.startswith("guidance:")},
            "Crossing trace coverage mismatch")
    for case in cases:
        trace = guidance_csv(data, case)
        jumps = np.diff([r["nearest_idx"] for r in trace], prepend=trace[0]["nearest_idx"])
        require(len(trace) == case["ticks_executed"] == case["ticks"], "Crossing tick count mismatch")
        close(observation(trace, "t_s"), np.arange(len(trace)) * doc["protocol"]["dt_s"], "Crossing time base")
        cte = observation(trace, "cte_m")
        close(np.sqrt(np.mean(cte**2)), case[RMSE], "Crossing RMSE")
        close(max(cte), case[PEAK], "Crossing peak")
        progress = trace[-1]["progress_m"]
        close(progress, case["ordered_progress_m"], "Crossing ordered progress")
        close(100 * min(1, progress / case["course_length_m"]), case["path_completion_pct"], "Crossing completion")
        close([sum(row["jump_flag"] for row in trace), sum(jumps < -2), max(abs(jumps))],
              [case[k] for k in ("jump_count", "backward_resets", "max_abs_delta_idx")], "Crossing jumps")
    for group in doc["aggregates"]:
        selected = [r for r in rows_for(cases, PROPOSED, course=group["course"], profile=group["profile"],
                                       mode=group["mode"])]
        require(len(selected) == group["rollouts"] == len(SEEDS), "Crossing seed coverage mismatch")
        for field in (RMSE, PEAK, "path_completion_pct", "ordered_progress_m"):
            close(mean(r[field] for r in selected), group[field], "Crossing aggregate " + field)
        for field in ("jump_count", "backward_resets", "solver_failures"):
            require(sum(r[field] for r in selected) == group[field], "Crossing aggregate " + field)


def _reconcile_ros(data):
    doc = data["stage1b_ros2"]
    groups = (doc["heldout_144"], doc["unseen_hairpin_4"])
    all_runs = []
    for scope, progress, count in zip(groups, ("ros_heldout", "ros_unseen"), (144, 4), strict=True):
        runs = scope["runs"]
        signatures = {r["signature"] for r in data[progress]}
        require(len(runs) == len({tuple(r["case"]) for r in runs}) == count and
                all(r["signature"] in signatures and r["passed"] for r in runs), "ROS 2 run matrix mismatch")
        require(scope["total"]["planned"] == scope["total"]["recorded"] == scope["total"]["all_passed"] == count,
                "ROS 2 completion mismatch")
        all_runs.extend(runs)
    totals = doc["total"]
    require(doc["passed"] and totals["planned"] == totals["recorded"] == totals["all_passed"] == 148,
            "ROS 2 unified completion mismatch")
    counts = ("timed_ticks", "native_single_solve_ticks", "deadline_150ms_misses", "deadline_200ms_misses",
              "job_deadline_rejections", "worker_original_deadline_misses")
    require(all(totals[k] == sum(g["total"][k] for g in groups) for k in counts), "ROS 2 totals do not add")
    require(totals["timed_ticks"] == totals["native_single_solve_ticks"] == 22417
            and not any(totals[k] for k in counts[2:]), "ROS 2 timing totals differ")
    for field in ("solver_backend_ms", "horizon_policy_ms", "solver_plus_policy_ms",
                  "prepare_to_submit_ms", "freeze_to_publish_e2e_ms"):
        values = np.concatenate([r["latency_samples_ms"][field] for r in all_runs])
        s = totals[field]
        require(len(values) == s["count"] == totals["timed_ticks"], "ROS 2 latency count mismatch")
        close([values.mean(), *np.percentile(values, (50, 95, 99)), values.max()],
              [s[k] for k in ("mean", "p50", "p95", "p99", "max")], "ROS 2 latency " + field)


def _reconcile_attribution(data):
    doc = data["wo09a_attr"]
    records = [record for matrix in doc["matrix"].values() for cell in matrix.values() for record in cell.values()]
    records.extend(record for rows in doc["shaping_interventions"].values() for record in rows.values())
    for record in records:
        trace = data["attribution:" + Path(record["trace"]).name]
        require([r["tick"] for r in trace] == list(range(len(trace))), "Attribution time base is incomplete")
        close(max(r["cte_true_abs_m"] for r in trace), record["metrics"][PEAK], "Attribution peak CTE")
        close(doc["dt_s"] * sum(r["exceed_030"] for r in trace), record["metrics"][DURATION],
              "Attribution corridor duration")


def load_frozen_sources() -> dict:
    data = {}
    for key in SOURCES:
        text = frozen_bytes(key).decode()
        extension = frozen_path(key).suffix
        if extension == ".json":
            data[key] = json.loads(text)
        elif extension == ".jsonl":
            data[key] = [row for line in text.splitlines() if line.strip()
                         if (row := json.loads(line)).keys() != {"signature"}]
        elif extension == ".csv":
            data[key] = [{k: int(v) if k in ("jump_flag", "nearest_idx") else float(v) for k, v in row.items()}
                         for row in csv.DictReader(io.StringIO(text))]
        else:
            data[key] = text
    _reconcile_scorecard(data, "wo05b_heldout_v2", "heldout_progress")
    _reconcile_scorecard(data, "wo05b_unseen_v2", "unseen_progress")
    _reconcile_switching(data)
    _reconcile_guidance(data)
    _reconcile_ros(data)
    _reconcile_attribution(data)
    for seed, arm in zip((101, 202, 42), SEEDS, strict=True):
        key = f"policy_s{seed}"
        require(data[key]["extra_meta"]["seed"] == seed and
                data["stage1a_cpp"]["arms"][arm]["snapshot"]["sha256"] == SOURCES[key][1],
                "Locked policy snapshot mismatch")
    legacy = [*data["legacy_progress"], *data["d2_progress"]]
    for arm in LEGACY:
        rows = rows_for(legacy, arm)
        summary = data["d2_baselines"]["suite_ab"]["arms"][arm]["pooled"]
        require(len(rows) == summary["N"] == 648, "Legacy comparator count mismatch")
        require(sum(r["solver_failures"] for r in rows) == summary["solver_failures"], "Legacy failure count mismatch")
        close(mean(r[RMSE] for r in rows), summary["cross_track_mean_ep_rmse_m"], "Legacy comparator RMSE")
    hardware = data["wo06_hw"]
    require(hardware["progress"]["sha256"] == SOURCES["hardware_progress"][1] and
            len(data["hardware_progress"]) == hardware["closed_loop_episodes"] == 3024,
            "Hardware progress receipt mismatch")
    for condition, entry in hardware["conditions"].items():
        for arm, expected in entry["arms"].items():
            rows = rows_for(data["hardware_progress"], arm, condition=condition)
            require(len(rows) == expected["cases"], "Hardware arm coverage mismatch")
            close(1000 * mean(r[RMSE] for r in rows), expected["mean_episode_cross_track_rmse_mm"],
                  "Hardware arm RMSE mismatch")
    data["heldout_rows"] = [*data["heldout_progress"], *[r for r in legacy if r["arm"] in LEGACY]]
    return data


def calibration_rows(data):
    """Combine exact selection JSON with rows available only in the frozen lock receipt."""
    labels = {
        "d12_2a": "Analytic Prior", "frozen_v9_2a": "Mean-Objective Policy",
        "s42_best_balanced": "Medium-Hinge Policy, balanced checkpoint",
        "s42_best_reward": "Medium-Hinge Policy", "s42_final": "Medium-Hinge Policy, final checkpoint",
    }
    fields = ("n", "rmse_mm", "peak_p95_mm", "peak_p99_mm", "peak_max_mm", "cte_exceed_s_025",
              "cte_exceed_s_030", "cte_exceed_s_050", "prog_m", "norm_energy", "solver_failures")
    items = {label: data["wo05a_calib"][key] for key, label in labels.items()}
    strong = {"best_balanced": "Strong-Hinge Policy, balanced checkpoint", "best": "Strong-Hinge Policy"}
    for line in data["calibration_lock"].splitlines():
        match = re.search(r"v9_h4800_s42/(best(?:_balanced)?)\x60", line)
        if match and line.startswith("|"):
            values = [part.strip().strip("*") for part in line.split("|")[2:-1]]
            require(len(values) == len(fields), "Incomplete archived calibration row")
            items[strong[match[1]]] = dict(zip(fields, map(float, values), strict=True))
    require(len(items) == 7 and all(r["n"] == data["d0"]["metadata"]["cases_per_candidate"] for r in items.values()),
            "Calibration lock case count mismatch")
    return items


def probe_label(key, config) -> str:
    if key in PROBES:
        return PROBES[key]
    if key in SERIES:
        return name(key)
    parts = []
    for field, label in (("k_crab", "Crab"), ("k_kappa", "curvature"), ("psi_max", "heading cap"),
                         ("psi_decay", "heading decay"), ("rho_eso", "ESO decay"), ("lead_s", "lead")):
        value = config[field]
        if value is not None:
            parts.append(f"{label} {value:g}")
    return ", ".join(parts)


def stage_dimension(data) -> int:
    return int(re.search(r"USV_DYN_NMPC_NP == (\d+)", data["solver_layout"])[1])


def cpp_timing(data):
    return data["stage1a_cpp"]["arms"][LOCKED]["timing_ms"]


def ros_contrasts(data):
    paired = data["stage1b_ros2"]["heldout_144"]["scopes"]["pooled"]["paired"]
    return [(f"{name(a)} vs {name(b)}", metrics[RMSE])
            for key, metrics in paired.items() for a, b in [key.split("_vs_")]]


def attribution_rows(data):
    doc = data["wo09a_attr"]
    # Thrust asymmetry is swapped when the trajectory is mirrored.
    for key in ("ideal", "asym_5pct", "lag_100ms", "odom_delay_1tick", "lag100_odom1", "combined_hw"):
        alternate = key + "_swapped" if key in ("asym_5pct", "combined_hw") else key
        yield FACTORS[key], doc["matrix"]["ep_53"][key], doc["matrix"]["ep_53_mirror"][alternate]
    for key, label in MASKS.items():
        panel = doc["shaping_interventions"][key]
        yield label, {SEEDS[2]: panel["ep_53"]}, {SEEDS[2]: panel["ep_53_mirror"]}


def clean_sources(keys):
    """Expose provenance using stable source roles and byte hashes."""
    return {key: SOURCES[key][1] for key in keys}
