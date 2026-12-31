"""Mandatory native Qt migration checks, using the separate locked Qt environment."""
import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys


ROOT = Path(__file__).resolve().parents[1]
REQUIRED = (
    'test_stage_actions_and_narrow_geometry',
    'test_stage_navigation_preview',
    'test_stage_result_scope_and_recovery',
    'test_stage_switch_waits_for_admission_and_respects_reading',
    'test_qt_execution_review_keeps_full_targets_and_safe_default',
    'test_password_eye_is_inside_field_and_changes_only_display',
    'test_browse_inspections_and_switch_projects_without_dispatch_or_writes',
    'test_tree_highlight_is_continuous_across_child_indentation',
    'test_project_monitor_badge_uses_the_indentation_in_both_groups',
    'test_chat_focused_combo_popup_keeps_option_text_visible',
    'test_qt_monitor_selected_channel_text_survives_focus_and_scrolling',
    'test_qt_chat_selected_tool_receipt_text_stays_visible',
    'test_hidden_toolbar_recovers_from_view_menu_and_window_shortcut',
    'test_dut_form_construction_only_shows_the_owned_dialog',
    'test_dut_target_highlight_tracks_selection_and_keeps_result_colors',
    'test_qt_initial_display_only_shows_intended_top_level_windows',
    'test_qt_workspace_startup_only_shows_main_window',
    'test_module_selection_remains_neutral_while_power_is_pending',
    'test_failed_navigation_rejects_before_query_even_for_same_name',
    'test_ui_requires_batch_but_not_selected_dut',
    'test_agent_goal_uses_active_project_and_resumes_the_same_report',
    'test_agent_asks_for_missing_channel_once_without_contacting_model',
    'test_native_comparison_reads_only_the_authorized_peer_and_keeps_zcode_route',
    'test_toolbar_primary_action_keeps_normal_chat_route',
    'test_ambiguous_frozen_map_rejects_before_submit',
    'test_retry_while_cancelled_reader_is_still_exiting',
    'test_same_channel_other_project_discards_inflight_answer',
    'test_stop_retry_and_late_delivery_use_only_new_request',
    'test_late_result_after_batch_switch_is_discarded',
    'test_drafts_and_command_selection_stay_in_the_selected_session',
    'test_chat_uses_explicit_channel_with_real_send_and_literal_evidence',
    'test_chat_missing_ambiguous_sparse_and_expired_stay_local',
    'test_chat_switch_away_and_back_discards_old_receipt_and_keeps_new_query',
    'test_chat_discards_result_after_batch_binding_changes',
    'test_chat_keeps_identity_ordinary_and_continuous_diagnosis_routes',
    'test_chat_stop_button_cancels_only_local_read_and_retry_discards_late_receipt',
    'test_chat_requires_matching_structured_receipt_before_marking_complete',
    'test_chat_reader_failure_never_displays_a_completed_stage',
    'test_sidebar_actions_follow_only_the_rendered_project',
    'test_new_project_previews_and_creates_only_the_confirmed_named_child',
    'test_failed_creation_reports_the_stage_and_allows_correcting_the_same_inputs',
    'test_new_project_rejects_conflicts_invalid_paths_and_late_directory_claim',
    'test_old_draft_requires_reselecting_parent_and_cancel_does_not_create',
    'test_qt_wizard_recovers_legacy_draft_and_uses_main_start_confirmation',
    'test_creation_optional_pages_preserve_inputs_and_commit_first_revision',
    'test_environment_layout_keeps_two_duts_visible_in_default_wizard',
    'test_qt_wizard_saves_selected_field_feed_sources_and_keeps_legacy_defaults',
    'test_main_channel_entry_reuses_saved_configuration_and_keeps_old_dut_history',
    'test_qt_model_presets_derive_saved_plans_and_apply_to_recovered_creation_drafts',
    'test_qt_device_resource_details_follow_real_leases_and_unresolved_protection',
    'test_qt_aging_history_pages_and_exports_only_the_bound_batch',
    'test_qt_switch_preserves_reported_progress_and_separates_health_sources',
    'test_qt_dut_presence_displays_explicit_device_evidence_and_history',
    'test_qt_structured_archive_filters_identity_pages_and_drops_late_receipts',
    'test_progress_animation_reuses_transitions_and_stops_when_hidden',
    'test_round_caption_keeps_batch_tooltip_legible_across_projects',
    'test_project_status_is_consistent_across_navigation_cards_table_and_detail',
    'test_component_showcase_progress_states_controls_and_native_layout',
    'test_qt_monitor_confirms_only_checked_project_channels',
    'test_feedback_elides_batch_receipts_without_shrinking_chat',
    'test_qt_manual_update_uses_verified_download_and_waits_for_cancel_cleanup',
    'test_qt_auto_update_unread_and_busy_status',
    'test_qt_auto_update_waits_for_first_import_and_keeps_notice_on_failure',
    'test_qt_auto_update_manual_join_and_cached_priority',
    'test_portable_update_later_busy_and_restart_preserves_session',
    'test_setup_update_later_busy_and_restart_preserves_session',
    'test_qt_device_management_shows_readonly_inventory_and_active_workspace_leases',
    'test_qt_table_sorting_keeps_source_rows_selection_and_preferences',
    'test_layout_ratios_reload_window_pages_and_visible_splitter_panes',
    'test_qt_column_widths_drag_restore_and_survive_column_switches',
    'test_qt_test_items_restore_column_widths_and_center_refreshed_data',
    'test_qt_test_items_use_available_height_and_restore_dragged_proportions',
    'test_qt_data_table_alignment_preserves_native_editors_and_checkbox_input',
    'test_qt_ai_report_dialog_follows_up_on_retained_material',
    'test_qt_reopens_local_device_chat_from_an_older_power_run',
    'test_qt_ai_report_handoff_confirms_legacy_target_without_sending',
    'test_qt_ai_case_confirmation_keeps_source_and_shared_revision',
    'test_qt_ai_report_confirmation_binds_the_project_and_report_ids',
    'test_qt_ai_chat_sends_and_reopens_original_persisted_history',
    'test_qt_reopened_chat_displays_only_its_saved_context_usage_as_history',
    'test_qt_ordinary_reply_event_cancelled_without_body_keeps_request_identity',
    'test_qt_chat_switches_to_configured_local_channel_without_model_or_device',
    'test_qt_chat_reads_only_the_open_project_serial_monitor',
    'test_qt_warning_queue_lifecycle',
    'test_qt_project_busy_warning_first_paint',
    'test_qt_project_warning_mixed_queue',
    'test_qt_business_warnings_first_paint',
    'test_qt_periodic_refresh_reports_read_failure_without_blocking_other_actions',
    'test_pc_continuous_diagnosis_uses_local_scope_and_keeps_query_evidence',
    'test_qt_supplement_receipts_survive_late_snapshots_and_only_confirm_next_transport',
    'test_qt_session_manager_confirms_exact_batch_and_keeps_other_chat_input',
    'test_workspace_history_deletes_from_menu_and_manager_without_confirmation',
    'test_qt_model_settings_use_shared_store_and_original_client',
    'test_qt_parallel_model_test_shows_first_result_and_ignores_closed_window',
    'test_qt_independent_device_windows_are_scoped',
    'test_qt_independent_onu_confirms_without_project_and_with_another_project',
    'test_qt_onu_confirmation_rechecks_window_and_project',
    'test_qt_empty_workspace_enters_native_power_setup',
    'test_qt_wiring_retry_chat_recovers_original_message',
    'test_qt_empty_workspace_reopens_waiting_input_receipt',
    'test_qt_unified_workspace_chat_keeps_session_across_entries',
    'test_qt_stop_workspace_reply_releases_project_before_late_model_returns',
    'test_qt_model_output_limit_reaches_project_transcript_and_request_details',
    'test_qt_native_skill_teaching_and_readonly_replay_in_project',
    'test_global_assistant_one_turn_project_and_temporary_telnet_target',
    'test_named_version_query_from_workspace_approves_and_reads_requested_dut',
    'test_chat_presents_next_poll_after_another_receipt_raises',
    'test_qt_workspace_power_request_uses_original_confirmation',
    'test_qt_session_switch_keeps_new_button_visually_stable',
    'test_qt_busy_button_appearance_preserves_enabled_styles_and_immediate_lock',
    'test_qt_history_shows_interrupted_job_without_a_review_action',
    'test_qt_interruption_review_updates_attention_and_keeps_original_history',
    'test_qt_reopens_after_stale_resource_without_reviewing_verdict',
    'test_closed_workbench_releases_owner_refs_only_after_qt_disposal',
    'test_closed_workbench_retains_owner_refs_when_final_archive_unconfirmed',
    'test_qt_system_health_shows_live_observations_and_collapses',
    'test_qt_archived_logs_pages_original_workspace_and_serial_text_with_local_export',
    'test_qt_imported_connection_uses_confirmed_local_choice_without_connecting',
    'test_qt_remote_menus_offer_project_scope_and_platform_settings',
    'test_qt_remote_scope_confirm_binds_project_ids_and_cancel_preserves_grants',
    'test_qt_configuration_recovers_raw_editor_input_and_confirmed_discard',
    'test_qt_recent_menu_reopens_project_and_forgets_without_closing',
    'test_qt_single_power_uses_selected_port_and_requires_local_confirmation',
    'test_qt_c300_cleanup_lookup_and_confirmation_reuse_original_retry',
    'test_qt_onu_save_keeps_c300_prompt_and_c600_explicit_option',
    'test_qt_onu_registered_delete_follows_confirmed_batch_and_shows_each_result',
    'test_qt_onu_batch_registration_uses_readonly_preview_and_confirmed_ids',
    'test_qt_onu_profiles_discovery_and_stop_from_project_details',
    'test_qt_parameter_serial_observation_waits_for_stop_and_leaves_manual_terminal',
    'test_qt_parameter_window_real_preflight_cancel_and_safe_stop',
    'test_qt_dut_and_parameter_writer_share_project_login_draft',
    'test_live_logs_apply_batches_at_capacity_without_rebuilding_document',
    'test_global_log_filter_pins_project_identity_across_navigation_and_close',
    'test_archive_ids_and_log_project_names_fit_available_width',
    'test_workbench_shortcuts_bind_original_project_and_task',
    'test_qt_navigation_opens_saved_template_sources_and_cached_devices',
    'test_overview_metrics_and_filter_follow_project_identity_and_latest_evidence',
    'test_qt_full_upgrade_logs_are_readonly_and_close_with_engine',
    'test_qt_full_upgrade_without_power_requires_manual_restart_acknowledgement',
    'test_qt_firmware_preview_cancel_and_safe_stop_survive_window_reopen',
    'test_qt_legacy_import_menu_uses_original_backup_and_selects_new_project',
    'test_qt_voice_preserves_queried_line_and_original_ordered_codec_write',
    'test_qt_voice_batch_edits_and_confirms_distinct_accounts',
    'test_qt_dut_management_clear_keeps_line_slots_and_supported_fields',
    'test_qt_tr069_capability_fields_keep_manual_action_separate_from_query',
    'test_qt_wifi_actual_caps_dual_sync_password_and_responsive_forms',
    'test_qt_dut_blank_forms_and_selective_write',
    'test_qt_wifi_common_choices_for_different_targets',
    'test_qt_wifi_dual_radio_conflicts_slots_and_cross_tab_invalidation',
    'test_qt_wifi_direct_write_rechecks_each_radio_and_keeps_other_draft',
    'test_qt_wifi_6g_query_then_increment_isolated_from_dual_band',
    'test_qt_wifi_6g_partial_query_and_changed_targets_allow_manual_settings',
    'test_qt_wifi_6g_manual_and_per_dut_channel_menu_use_one_confirmation',
    'test_qt_wifi_dual_channel_draft_combines_both_radios_with_name_on_execute',
    'test_qt_wifi_ssid_increment_segment_selection_and_readback',
    'test_qt_wifi_confirm_increment_switch_and_stop_preserve_unverified_state',
    'test_qt_wan_query_shared_details_rules_and_actual_modify_payload',
    'test_qt_wan_different_details_invalidation_switch_and_safe_stop',
    'test_qt_dut_confirmation_query_and_responsive_layout',
    'test_qt_dut_connection_fold_shares_tabs_and_remembers_actual_close',
    'test_qt_dut_connection_folds_only_on_accepted_job_and_reveals_review',
    'test_qt_dut_close_switch_reopen_and_stop_wait_for_original_job',
    'test_existing_workspace_receives_open_request_without_second_gui',
    'test_forwarded_project_activates_existing_workspace',
    'test_feishu_sdk_repair_is_opt_in_and_requests_safe_close',
    'test_qt_history_requests_safe_stop_only_after_local_confirmation',
    'test_qt_controlled_extension_preview_starts_unchecked_and_approves_only_reviewed_hash',
    'test_qt_feishu_automatic_notifications_require_local_confirmation',
    'test_feishu_notification_network_preserves_drafts_and_checks_adapter',
    'test_platform_credential_dialog_masks_secret_and_saves_only_after_confirmation',
    'test_platform_binding_copies_only_the_current_waiting_message',
    'test_platform_status_separates_notifications_and_refreshes_only_during_close',
    'test_platform_close_refresh_preserves_input_trial_receipt_and_immediate_exit',
    'test_native_adapter_maps_real_windows_widget',
    'test_qt_repairs_restart_only_after_worker_and_single_instance_are_closed',
    'test_native_adapter_rejects_missing_scope_wrong_thread_and_dialog',
    'test_close_waits_for_actual_worker_cleanup',
    'test_native_new_project_dialog_calls_original_store_and_switches_without_tasks',
    'test_background_thread_cannot_update_presentation',
    'test_cards_table_search_and_navigation_share_identity',
    'test_form_wheel_scrolls_without_editing_values',
    'test_global_menu_indicators_are_single_centered_and_native',
    'test_menu_indicator_styles_do_not_paint_non_menu_buttons',
    'test_qt_chat_menu_buttons_use_themed_controls',
    'test_qt_native_round_chat_states',
    'test_global_spin_boxes_match_form_and_preserve_native_behavior',
    'test_demo_metrics_keep_task_and_health_distinct',
    'test_log_buffer_is_bounded_and_event_loop_stays_responsive',
    'test_qt_log_scopes_and_export_keep_the_exact_job_channel_and_frozen_selection',
    'test_qt_reopens_original_task_history_and_pages_with_project_isolation',
    'test_qt_legacy_run_history_reopens_without_a_job_database',
    'test_project_switch_keeps_snapshots_and_filters_logs',
    'test_project_log_scope_tracks_selected_duts_on_refresh_and_project_switch',
    'test_responsive_layout_and_native_captures',
    'test_single_card_uses_available_width_and_logs_are_draggable',
    'test_qt_start_switch_stop_and_exit_wait_for_original_job',
    'test_qt_disjoint_project_power_starts_and_stop_is_project_scoped',
    'test_qt_operator_stop_waits_for_original_process_receipt',
    'test_qt_pipeline_choices_prestart_original_serial_terminal_before_environment',
    'test_qt_resume_matrix_list_confirmation_and_after_run_progress',
    'test_qt_postrun_resume_shows_waiting_and_cancels_remaining_channels',
    'test_qt_declined_confirmation_never_starts_a_job',
    'test_qt_configuration_changed_during_confirmation_blocks_dispatch',
    'test_qt_blocker_review_opens_original_project_and_marks_missing_dut_channels',
    'test_qt_blocker_review_waits_for_existing_editor_and_focuses_runtime_field',
    'test_qt_blocker_review_locates_module_controls_without_dispatch',
    'test_qt_blocker_review_keeps_current_project_when_original_is_gone',
    'test_live_refresh_preserves_navigation_selection_and_config_controls',
    'test_qt_configuration_tabs_save_and_reopen_original_values',
    'test_qt_configuration_buttons_never_show_as_temporary_windows',
    'test_qt_property_configuration_and_plaintext_history_are_project_scoped',
    'test_qt_property_capture_preview_confirmation_and_stop_controls',
    'test_qt_test_items_require_confirmation_and_summarize_each_dut',
    'test_qt_per_dut_command_expectations_preserve_text_and_validate_paste',
    'test_qt_test_item_defaults_menu_replaces_only_the_current_project_draft',
    'test_qt_test_items_scope_follows_saved_environment',
    'test_qt_pretest_freezes_editor_draft_and_closing_requests_safe_stop',
    'test_qt_pretest_review_limits_targets_and_resets_each_time',
    'test_qt_pretest_reviews_property_baselines_and_shows_property_results',
    'test_qt_version_query_binds_one_channel_and_fills_only_read_only_fields',
    'test_qt_push_trial_uses_confirmed_draft_and_reports_platform_acceptance',
    'test_qt_configuration_cancel_and_reload_keep_original_files',
    'test_qt_configuration_save_remains_bound_when_switching_projects',
    'test_qt_configuration_save_busy_close_keeps_event_loop_responsive',
    'test_channel_matrix_and_list_share_the_same_snapshots',
    'test_channel_snapshot_reuses_project_and_dut',
    'test_channel_snapshot_refreshes_fields_and_actions',
    'test_qt_channel_editor_preview_cancel_save_and_small_layout',
    'test_qt_channel_resources_filter_and_refresh_without_editing_the_draft',
    'test_qt_toolbar_refresh_updates_another_projects_editor_without_delaying_stop',
    'test_qt_channel_editor_stays_bound_across_project_switch_and_close',
    'test_qt_channel_candidate_rename_confirms_and_keeps_unsaved_fields',
    'test_qt_saved_channel_selection_drives_original_job_targets',
    'test_qt_serial_manual_send_confirmation_and_responsive_layout',
    'test_qt_serial_interactive_latency',
    'test_qt_serial_displays_prompt_during_slow_write',
    'test_qt_serial_eight_busy_ports',
    'test_qt_serial_sixteen_busy_ports',
    'test_qt_serial_selected_tab_enter_opens_and_sends',
    'test_qt_serial_command_history_navigation_and_send_receipts',
    'test_qt_serial_receive_area_edits_independently_during_output',
    'test_qt_serial_body_wrap_input_method_and_scrollback_trim',
    'test_qt_serial_receive_area_preserves_draft_on_cancel_failure_and_lock',
    'test_qt_serial_command_history_project_port_and_workspace_lifetime',
    'test_qt_serial_close_worker_refusal_keeps_live_output_until_retry',
    'test_qt_serial_shared_owner_close_confirmation_and_control_lock',
    'test_qt_serial_passive_snapshot_after_display_clear',
    'test_qt_serial_window_minimize_and_pin_preserve_live_session',
    'test_qt_serial_scrollbar_menu_uses_chinese_and_scrolls',
    'test_qt_serial_tab_menu_opens_clicked_target_log_directory',
    'test_qt_global_font_presets_update_open_windows_and_keep_active_task',
    'test_global_scrollbar_menus_use_chinese_and_scroll',
    'test_qt_serial_scroll_project_switch_and_exit_wait_for_reader',
    'test_qt_tool_windows_restore_project_geometry_and_save_on_parent_close',
    'test_qt_module_windows_restore_legacy_sizes_and_save_through_project_lifecycle',
    'test_qt_configuration_windows_restore_last_close_over_legacy_ratios',
    'test_qt_project_menu_shortcuts_and_directory_follow_selected_project',
    'test_qt_project_menu_confirms_layout_migration_and_reopens_project',
    'test_qt_delete_project_menu_confirms_exact_folder_and_refreshes_projects',
    'test_qt_dut_status_height_restores_adjusts_and_saves_each_tab',
    'test_qt_channel_log_menu_preserves_project_and_current_wifi_attempt',
    'test_qt_channel_history_follows_original_batch_and_after_run_resume',
    'test_qt_history_result_files_open_selected_snapshot_after_workspace_restart',
    'test_qt_power_batch_history_filters_and_opens_exact_project_results',
    'test_qt_project_tasks_and_logs_opens_scoped_history_and_preserves_reading',
    'test_qt_saved_material_summary_uses_selected_history_and_discards_late_reads',
    'test_qt_saved_material_report_reopens_exact_history_without_source_read',
    'test_qt_multi_channel_saved_material_summary_preserves_independent_and_cancelled_results',
    'test_qt_saved_material_error_and_cancel_leave_active_fake_power_job_unchanged',
    'test_qt_live_power_logs_display_dut_and_physical_channel_separately',
    'test_qt_live_ai_log_is_summarized_and_archived_original_stays_readable',
    'test_qt_chat_formats_markdown_preserves_selection_and_uses_original_shortcuts',
    'test_qt_report_and_chat_share_reply_formatting',
    'test_qt_reading_summary_and_tables_survive_streaming_and_resize',
    'test_qt_chat_keeps_typing_focus_after_send',
    'test_qt_web_search_grant_and_verified_citation_click',
    'test_qt_project_question_continues_from_visible_composer_once',
    'test_qt_failed_project_handoff_stays_in_transcript',
    'test_qt_power_round_followup_from_visible_composer',
    'test_qt_session_list_distinguishes_threads_and_preserves_selection_on_refresh',
    'test_qt_chat_follows_latest_without_interrupting_history_reading',
    'test_qt_chat_wait_indicator_tracks_only_current_turn',
)


# Includes interpreter/desktop startup and native window captures for every case.
# Individual operation and shutdown deadlines remain enforced within each test.
NATIVE_TIMEOUT_SECONDS = 30 + 4 * len(REQUIRED)


def missing_native_cases(output):
    # unittest writes the case prefix before executing the test. A Python warning
    # may sit between that prefix and the outcome on the same stream.
    completed = set(re.findall(
        r'^(test_\w+) \([^\n)]+\) \.\.\. (?:[^\n]*Warning:[^\n]*\n(?:[ \t][^\n]*\n)*)*ok$',
        output, re.M))
    return [name for name in REQUIRED if name not in completed]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--python', type=Path)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args(argv)
    interpreter = args.python or Path(os.environ.get('LOCALAPPDATA', str(Path.home()))) / 'LineCheckAssistant/qt-dev-py39/Scripts/python.exe'
    if not interpreter.is_file():
        parser.error('Qt interpreter missing; run scripts/setup_qt_environment.ps1 -WithBusinessDependencies')
    from verify_gui_test_coverage import check
    errors = check(ROOT)
    if errors:
        print('\n'.join(errors))
        return 1
    sys.path.insert(0, str(ROOT))
    from scripts.gui_test_process import run_gui_child
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    results = []
    for scale in ('1', '1.25', '1.5'):
        directory = output / ('scale-' + scale)
        directory.mkdir(exist_ok=True)
        env = dict(os.environ, QT_SCALE_FACTOR=scale, QT_QPA_PLATFORM='windows',
                   DUTPILOT_QT_CAPTURE_DIRECTORY=str(directory), PYTHONFAULTHANDLER='1')
        try:
            result = run_gui_child([str(interpreter), str(ROOT / 'scripts/run_tests.py'), 'qt_workbench_probe',
                                    'qt_project_wizard_probe', 'qt_typed_status_probe', 'qt_channel_evidence_probe',
                                    'qt_aging_inspection_probe', 'qt_project_stages_probe', '-v'],
                framework='qt', native_render=True, cwd=str(ROOT), timeout=NATIVE_TIMEOUT_SECONDS,
                capture_output=True, text=True, encoding='utf-8', env=env)
            text = result.stdout + '\n' + result.stderr
            (directory / 'tests.txt').write_text(text, encoding='utf-8')
            count = re.search(r'Ran (\d+) tests', text)
            missing = missing_native_cases(text)
            passed = result.returncode == 0 and count and int(count[1]) == len(REQUIRED) and not missing
            results.append(dict(scale=scale, passed=bool(passed), tests=int(count[1]) if count else 0,
                                missing=missing, evidence=result.offscreen_report))
        except (AssertionError, OSError) as error:
            (directory / 'tests.txt').write_text(str(error), encoding='utf-8')
            results.append(dict(scale=scale, passed=False, error=str(error)))
        except subprocess.TimeoutExpired as error:
            output_so_far = '\n'.join(stream.decode('utf-8', errors='replace') if isinstance(stream, bytes) else stream
                                      for stream in (error.stdout, error.stderr) if stream)
            message = f'Qt native suite exceeded {error.timeout} seconds'
            (directory / 'tests.txt').write_text(output_so_far + '\n' + message, encoding='utf-8')
            results.append(dict(scale=scale, passed=False, error=message))
        print('QT_NATIVE_SCALE', scale, 'PASS' if results[-1]['passed'] else 'FAIL', flush=True)
    (output / 'results.json').write_text(json.dumps(results, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    return 0 if all(row['passed'] for row in results) else 1


if __name__ == '__main__':
    sys.exit(main())
