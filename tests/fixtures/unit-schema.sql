CREATE TABLE `unit_attribute_m` (
    `attribute_id` INTEGER NOT NULL,
    `name` TEXT NOT NULL,
    `name_en` TEXT,
    PRIMARY KEY (`attribute_id`)
);

CREATE TABLE `unit_type_m` (
    `unit_type_id` INTEGER NOT NULL,
    `name` TEXT NOT NULL,
    `name_en` TEXT,
    `speaker_name` TEXT NOT NULL,
    `speaker_name_en` TEXT,
    `asset_background_id` INTEGER,
    `image_button_asset` TEXT,
    `image_button_asset_en` TEXT,
    `background_color` TEXT NOT NULL,
    `background_color_en` TEXT,
    `name_image_asset` TEXT,
    `name_image_asset_en` TEXT,
    `album_series_name_image_asset` TEXT,
    `album_series_name_image_asset_en` TEXT,
    `skit_icon_asset` TEXT,
    `named_skit_icon_asset` TEXT,
    `named_skit_icon_asset_en` TEXT,
    `name_plate_icon_asset` TEXT,
    `age` TEXT NOT NULL,
    `age_en` TEXT,
    `birthday` TEXT,
    `birthday_en` TEXT,
    `school` TEXT,
    `school_en` TEXT,
    `hobby` TEXT,
    `hobby_en` TEXT,
    `blood_type` TEXT,
    `blood_type_en` TEXT,
    `height` TEXT,
    `height_en` TEXT,
    `three_size` TEXT,
    `three_size_en` TEXT,
    `member_category` INTEGER NOT NULL,
    `cv` TEXT,
    `cv_en` TEXT,
    `original_attribute_id` INTEGER,
    `release_tag` TEXT, `_encryption_release_id` INTEGER NULL,
    PRIMARY KEY (`unit_type_id`)
);

CREATE TABLE `unit_m` (
    `unit_id` INTEGER NOT NULL,
    `unit_number` INTEGER NOT NULL,
    `unit_type_id` INTEGER NOT NULL,
    `album_series_id` INTEGER,
    `eponym` TEXT,
    `eponym_en` TEXT,
    `name` TEXT NOT NULL,
    `name_en` TEXT,
    `normal_card_id` INTEGER NOT NULL,
    `rank_max_card_id` INTEGER NOT NULL,
    `normal_icon_asset` TEXT NOT NULL,
    `normal_icon_asset_en` TEXT,
    `rank_max_icon_asset` TEXT NOT NULL,
    `rank_max_icon_asset_en` TEXT,
    `normal_unit_navi_asset_id` INTEGER NOT NULL,
    `rank_max_unit_navi_asset_id` INTEGER NOT NULL,
    `rarity` INTEGER NOT NULL,
    `attribute_id` INTEGER NOT NULL,
    `default_unit_skill_id` INTEGER,
    `skill_asset_voice_id` INTEGER,
    `default_leader_skill_id` INTEGER,
    `default_removable_skill_capacity` INTEGER NOT NULL,
    `max_removable_skill_capacity` INTEGER NOT NULL,
    `disable_rank_up` INTEGER NOT NULL,
    `rank_min` INTEGER NOT NULL,
    `rank_max` INTEGER NOT NULL,
    `unit_level_up_pattern_id` INTEGER NOT NULL,
    `hp_max` INTEGER NOT NULL,
    `smile_max` INTEGER NOT NULL,
    `pure_max` INTEGER NOT NULL,
    `cool_max` INTEGER NOT NULL,
    `reinforce_item_rank_up_cost` INTEGER,
    `sub_unit_type_id` INTEGER,
    `release_tag` TEXT, `_encryption_release_id` INTEGER NULL,
    PRIMARY KEY (`unit_id`)
);

CREATE TABLE `member_tag_m` (
    `member_tag_id` INTEGER NOT NULL,
    `name` TEXT NOT NULL,
    `name_en` TEXT,
    `img_asset` TEXT,
    `img_asset_en` TEXT,
    `display_flag` INTEGER NOT NULL,
    `num_of_members` INTEGER,
    `release_tag` TEXT, `_encryption_release_id` INTEGER NULL,
    PRIMARY KEY (`member_tag_id`)
);

CREATE TABLE `unit_type_member_tag_m` (
    `unit_type_id` INTEGER NOT NULL,
    `member_tag_id` INTEGER NOT NULL,
    PRIMARY KEY (`unit_type_id`,`member_tag_id`)
);

CREATE TABLE `unit_member_tag_m` (
    `unit_id` INTEGER NOT NULL,
    `member_tag_id` INTEGER NOT NULL,
    PRIMARY KEY (`unit_id`,`member_tag_id`)
);

CREATE TABLE `unit_level_up_pattern_m` (
    `unit_level_up_pattern_id` INTEGER NOT NULL,
    `unit_level` INTEGER NOT NULL,
    `next_exp` INTEGER NOT NULL,
    `hp_diff` INTEGER NOT NULL,
    `smile_diff` INTEGER NOT NULL,
    `pure_diff` INTEGER NOT NULL,
    `cool_diff` INTEGER NOT NULL,
    `merge_exp` INTEGER NOT NULL,
    `merge_cost` INTEGER NOT NULL,
    `sale_price` INTEGER NOT NULL,
    PRIMARY KEY (`unit_level_up_pattern_id`,`unit_level`)
);

CREATE TABLE `unit_base_function_voice_m` (
    `unit_base_function_voice_id` INTEGER NOT NULL,
    `unit_type_id` INTEGER NOT NULL,
    `unit_status` INTEGER NOT NULL,
    `function_id` INTEGER NOT NULL,
    `function_type` INTEGER NOT NULL,
    `asset_voice_id` INTEGER NOT NULL,
    `weight` INTEGER NOT NULL,
    PRIMARY KEY (`unit_base_function_voice_id`)
);

CREATE TABLE `unit_function_voice_m` (
    `unit_function_voice_id` INTEGER NOT NULL,
    `unit_id` INTEGER NOT NULL,
    `unit_status` INTEGER NOT NULL,
    `function_id` INTEGER NOT NULL,
    `function_type` INTEGER NOT NULL,
    `asset_voice_id` INTEGER NOT NULL,
    `weight` INTEGER NOT NULL,
    PRIMARY KEY (`unit_function_voice_id`)
);

CREATE TABLE `unit_base_random_voice_m` (
    `unit_base_random_voice_id` INTEGER NOT NULL,
    `unit_type_id` INTEGER NOT NULL,
    `unit_status` INTEGER NOT NULL,
    `asset_voice_id` INTEGER NOT NULL,
    `weight` INTEGER NOT NULL,
    PRIMARY KEY (`unit_base_random_voice_id`)
);

CREATE TABLE `unit_random_voice_m` (
    `unit_random_voice_id` INTEGER NOT NULL,
    `unit_id` INTEGER NOT NULL,
    `unit_status` INTEGER NOT NULL,
    `asset_voice_id` INTEGER NOT NULL,
    `weight` INTEGER NOT NULL,
    PRIMARY KEY (`unit_random_voice_id`)
);

CREATE TABLE `unit_base_touch_voice_m` (
    `unit_base_touch_voice_id` INTEGER NOT NULL,
    `unit_type_id` INTEGER NOT NULL,
    `unit_status` INTEGER NOT NULL,
    `from_x` INTEGER NOT NULL,
    `from_y` INTEGER NOT NULL,
    `to_x` INTEGER NOT NULL,
    `to_y` INTEGER NOT NULL,
    `asset_voice_id` INTEGER NOT NULL,
    `weight` INTEGER NOT NULL,
    `min_rarity` INTEGER NOT NULL,
    PRIMARY KEY (`unit_base_touch_voice_id`)
);

CREATE TABLE `unit_touch_voice_m` (
    `unit_touch_voice_id` INTEGER NOT NULL,
    `unit_id` INTEGER NOT NULL,
    `unit_status` INTEGER NOT NULL,
    `from_x` INTEGER NOT NULL,
    `from_y` INTEGER NOT NULL,
    `to_x` INTEGER NOT NULL,
    `to_y` INTEGER NOT NULL,
    `asset_voice_id` INTEGER NOT NULL,
    `weight` INTEGER NOT NULL,
    PRIMARY KEY (`unit_touch_voice_id`)
);

CREATE TABLE `unit_base_time_voice_m` (
    `unit_base_time_voice_id` INTEGER NOT NULL,
    `unit_type_id` INTEGER NOT NULL,
    `unit_status` INTEGER NOT NULL,
    `time_from` TEXT NOT NULL,
    `time_from_en` TEXT,
    `time_to` TEXT NOT NULL,
    `time_to_en` TEXT,
    `asset_voice_id` INTEGER NOT NULL,
    `weight` INTEGER NOT NULL,
    `min_rarity` INTEGER NOT NULL,
    PRIMARY KEY (`unit_base_time_voice_id`)
);

CREATE TABLE `unit_time_voice_m` (
    `unit_time_voice_id` INTEGER NOT NULL,
    `unit_id` INTEGER NOT NULL,
    `unit_status` INTEGER NOT NULL,
    `time_from` TEXT NOT NULL,
    `time_from_en` TEXT,
    `time_to` TEXT NOT NULL,
    `time_to_en` TEXT,
    `asset_voice_id` INTEGER NOT NULL,
    `weight` INTEGER NOT NULL,
    PRIMARY KEY (`unit_time_voice_id`)
);

CREATE TABLE `unit_period_voice_m` (
    `unit_period_voice_id` INTEGER NOT NULL,
    `unit_type_id` INTEGER,
    `unit_id` INTEGER,
    `unit_status` INTEGER NOT NULL,
    `month_from` INTEGER NOT NULL,
    `day_from` INTEGER NOT NULL,
    `month_to` INTEGER NOT NULL,
    `day_to` INTEGER NOT NULL,
    `asset_voice_id` INTEGER NOT NULL,
    `weight` INTEGER NOT NULL,
    PRIMARY KEY (`unit_period_voice_id`)
);

CREATE TABLE `unit_birthday_voice_m` (
    `unit_birthday_voice_id` INTEGER NOT NULL,
    `unit_type_id` INTEGER NOT NULL,
    `asset_voice_id` INTEGER NOT NULL,
    `weight` INTEGER NOT NULL,
    PRIMARY KEY (`unit_birthday_voice_id`)
);

CREATE TABLE `unit_skill_m` (
    `unit_skill_id` INTEGER NOT NULL,
    `name` TEXT NOT NULL,
    `name_en` TEXT,
    `max_level` INTEGER NOT NULL,
    `skill_effect_type` INTEGER NOT NULL,
    `discharge_type` INTEGER NOT NULL,
    `trigger_type` INTEGER NOT NULL,
    `trigger_effect_type` INTEGER,
    `unit_skill_level_up_pattern_id` INTEGER NOT NULL,
    `string_key_trigger` TEXT,
    `string_key_effect` TEXT,
    `string_key_long_description` TEXT,
    `release_tag` TEXT, `_encryption_release_id` INTEGER NULL,
    PRIMARY KEY (`unit_skill_id`)
);

CREATE TABLE `unit_skill_combo_pattern_m` (
    `unit_skill_combo_pattern_id` INTEGER NOT NULL,
    `combo_count` INTEGER NOT NULL,
    `bonus_rate` REAL NOT NULL,
    PRIMARY KEY (`unit_skill_combo_pattern_id`,`combo_count`)
);

CREATE TABLE `unit_skill_control_m` (
    `unit_skill_control_id` INTEGER NOT NULL,
    `combo_bonus` REAL NOT NULL,
    `combo_bonus_fixed` INTEGER NOT NULL,
    `perfect_bonus` REAL NOT NULL,
    `perfect_bonus_fixed` INTEGER NOT NULL,
    `totally_perfect_bonus` REAL NOT NULL,
    `max_heal_bonus` INTEGER NOT NULL,
    PRIMARY KEY (`unit_skill_control_id`)
);

CREATE TABLE `unit_skill_effect_target_m` (
    `unit_skill_id` INTEGER NOT NULL,
    `reference_type` INTEGER NOT NULL,
    `effect_target` INTEGER NOT NULL,
    PRIMARY KEY (`unit_skill_id`,`reference_type`,`effect_target`)
);

CREATE TABLE `unit_skill_heal_bonus_m` (
    `total_hp` INTEGER NOT NULL,
    `bonus_rate` REAL NOT NULL,
    PRIMARY KEY (`total_hp`)
);

CREATE TABLE `unit_skill_trigger_target_m` (
    `unit_skill_id` INTEGER NOT NULL,
    `reference_type` INTEGER NOT NULL,
    `trigger_target` INTEGER NOT NULL,
    PRIMARY KEY (`unit_skill_id`,`reference_type`,`trigger_target`)
);

CREATE TABLE `unit_skill_level_up_pattern_m` (
    `unit_skill_level_up_pattern_id` INTEGER NOT NULL,
    `skill_level` INTEGER NOT NULL,
    `next_exp` INTEGER NOT NULL,
    PRIMARY KEY (`unit_skill_level_up_pattern_id`,`skill_level`)
);

CREATE TABLE `unit_skill_level_m` (
    `unit_skill_id` INTEGER NOT NULL,
    `skill_level` INTEGER NOT NULL,
    `effect_range` INTEGER,
    `effect_value` REAL NOT NULL,
    `discharge_time` REAL NOT NULL,
    `trigger_value` INTEGER NOT NULL,
    `trigger_limit` INTEGER,
    `activation_rate` INTEGER NOT NULL,
    `unit_skill_combo_pattern_id` INTEGER,
    `spark_count_limit` INTEGER,
    `grant_exp` INTEGER NOT NULL,
    `release_tag` TEXT, `_encryption_release_id` INTEGER NULL,
    PRIMARY KEY (`unit_skill_id`,`skill_level`)
);

CREATE TABLE `unit_leader_skill_m` (
    `unit_leader_skill_id` INTEGER NOT NULL,
    `leader_skill_effect_type` INTEGER NOT NULL,
    `effect_value` INTEGER NOT NULL,
    `name_string_key` TEXT,
    `release_tag` TEXT, `_encryption_release_id` INTEGER NULL,
    PRIMARY KEY (`unit_leader_skill_id`)
);

CREATE TABLE `unit_leader_skill_extra_m` (
    `unit_leader_skill_id` INTEGER NOT NULL,
    `member_tag_id` INTEGER NOT NULL,
    `leader_skill_effect_type` INTEGER NOT NULL,
    `effect_value` INTEGER NOT NULL,
    PRIMARY KEY (`unit_leader_skill_id`)
);

CREATE TABLE `unit_navi_asset_m` (
    `unit_navi_asset_id` INTEGER NOT NULL,
    `unit_navi_asset` TEXT NOT NULL,
    `unit_navi_asset_en` TEXT,
    `release_tag` TEXT, `_encryption_release_id` INTEGER NULL,
    PRIMARY KEY (`unit_navi_asset_id`)
);

CREATE TABLE `unit_navi_asset_position_m` (
    `unit_navi_asset_id` INTEGER NOT NULL,
    `move_x` INTEGER NOT NULL,
    `move_y` INTEGER NOT NULL,
    `scale` REAL,
    PRIMARY KEY (`unit_navi_asset_id`)
);

CREATE TABLE `unit_pair_m` (
    `unit_pair_id` INTEGER NOT NULL,
    `pair` INTEGER NOT NULL,
    `unit_id` INTEGER NOT NULL,
    `position` INTEGER NOT NULL,
    `rank` INTEGER NOT NULL,
    PRIMARY KEY (`unit_pair_id`)
);

CREATE TABLE `unit_removable_skill_m` (
    `unit_removable_skill_id` INTEGER NOT NULL,
    `name` TEXT NOT NULL,
    `name_en` TEXT,
    `skill_type` INTEGER NOT NULL,
    `unit_rarity` INTEGER,
    `level` INTEGER NOT NULL,
    `icon_asset` TEXT NOT NULL,
    `icon_asset_en` TEXT,
    `small_icon_asset` TEXT,
    `small_icon_asset_en` TEXT,
    `middle_icon_asset` TEXT,
    `middle_icon_asset_en` TEXT,
    `bond_asset` TEXT NOT NULL,
    `bond_asset_en` TEXT,
    `size` INTEGER NOT NULL,
    `description` TEXT,
    `description_en` TEXT,
    `effect_range` INTEGER NOT NULL,
    `effect_type` INTEGER NOT NULL,
    `effect_value` REAL NOT NULL,
    `fixed_value_flag` INTEGER NOT NULL,
    `target_reference_type` INTEGER NOT NULL,
    `target_type` INTEGER NOT NULL,
    `trigger_reference_type` INTEGER NOT NULL,
    `trigger_type` INTEGER NOT NULL,
    `sub_skill_id` INTEGER,
    `selling_price` INTEGER NOT NULL,
    `release_tag` TEXT, `_encryption_release_id` INTEGER NULL,
    PRIMARY KEY (`unit_removable_skill_id`)
);

CREATE TABLE `preset_deck_m` (
    `preset_deck_id` INTEGER NOT NULL,
    `deck_name` TEXT NOT NULL,
    `deck_name_en` TEXT,
    `release_tag` TEXT, `_encryption_release_id` INTEGER NULL,
    PRIMARY KEY (`preset_deck_id`)
);

CREATE TABLE `preset_deck_unit_m` (
    `preset_deck_id` INTEGER NOT NULL,
    `position` INTEGER NOT NULL,
    `is_replace_unit` INTEGER NOT NULL,
    `unit_id` INTEGER NOT NULL,
    `exp` INTEGER NOT NULL,
    `level` INTEGER NOT NULL,
    `love` INTEGER NOT NULL,
    `unit_skill_exp` INTEGER NOT NULL,
    `unit_skill_level` INTEGER NOT NULL,
    `max_hp` INTEGER NOT NULL,
    `unit_removable_skill_capacity` INTEGER,
    `is_rank_max` INTEGER NOT NULL,
    `is_level_max` INTEGER NOT NULL,
    `is_love_max` INTEGER NOT NULL,
    PRIMARY KEY (`preset_deck_id`,`position`)
);

CREATE TABLE `replace_unit_m` (
    `replace_unit_id` INTEGER NOT NULL,
    `unit_number` INTEGER,
    `unit_type_id` INTEGER NOT NULL,
    `eponym` TEXT NOT NULL,
    `eponym_en` TEXT,
    `name` TEXT NOT NULL,
    `name_en` TEXT,
    `normal_card_id` INTEGER NOT NULL,
    `rank_max_card_id` INTEGER NOT NULL,
    `normal_icon_asset` TEXT NOT NULL,
    `normal_icon_asset_en` TEXT,
    `rank_max_icon_asset` TEXT NOT NULL,
    `rank_max_icon_asset_en` TEXT,
    `normal_unit_navi_asset_id` INTEGER NOT NULL,
    `rank_max_unit_navi_asset_id` INTEGER NOT NULL,
    `rarity` INTEGER NOT NULL,
    `attribute_id` INTEGER NOT NULL,
    `default_unit_skill_id` INTEGER,
    `skill_asset_voice_id` INTEGER,
    `default_leader_skill_id` INTEGER,
    `default_removable_skill_capacity` INTEGER NOT NULL,
    `max_removable_skill_capacity` INTEGER NOT NULL,
    `disable_rank_up` INTEGER NOT NULL,
    `rank_min` INTEGER NOT NULL,
    `rank_max` INTEGER NOT NULL,
    `unit_level_up_pattern_id` INTEGER NOT NULL,
    `hp_max` INTEGER NOT NULL,
    `smile_max` INTEGER NOT NULL,
    `pure_max` INTEGER NOT NULL,
    `cool_max` INTEGER NOT NULL,
    `release_tag` TEXT, `_encryption_release_id` INTEGER NULL,
    PRIMARY KEY (`replace_unit_id`)
);

CREATE TABLE `hidden_unit_m` (
    `hidden_unit_id` INTEGER NOT NULL,
    `rarity` INTEGER NOT NULL,
    `member_category` INTEGER NOT NULL,
    `unit_navi_asset_id` INTEGER NOT NULL,
    `attribute_id` INTEGER NOT NULL,
    `skill_asset_voice_id` INTEGER,
    `trigger_type` INTEGER NOT NULL,
    `trigger_value` INTEGER NOT NULL,
    `activation_rate` INTEGER NOT NULL,
    `release_tag` TEXT, `_encryption_release_id` INTEGER NULL,
    PRIMARY KEY (`hidden_unit_id`)
);

CREATE TABLE `hidden_unit_skill_m` (
    `hidden_unit_id` INTEGER NOT NULL,
    `unit_skill_id` INTEGER NOT NULL,
    `unit_skill_level` INTEGER NOT NULL,
    `weight` INTEGER NOT NULL,
    PRIMARY KEY (`hidden_unit_id`,`unit_skill_id`,`unit_skill_level`)
);

CREATE TABLE `hidden_unit_setting_m` (
    `hidden_unit_setting_id` INTEGER NOT NULL,
    `hidden_unit_id` INTEGER NOT NULL,
    `live_category` INTEGER NOT NULL,
    `start_date` TEXT,
    `end_date` TEXT,
    PRIMARY KEY (`hidden_unit_setting_id`)
);

CREATE TABLE `skill_effect_type_m` (
    `id` INTEGER,
    `skill_effect_type` INTEGER NOT NULL,
    `type_name` TEXT NOT NULL,
    `type_name_en` TEXT,
    `notes_no` INTEGER,
    `bonus_type` INTEGER NOT NULL,
    PRIMARY KEY (`skill_effect_type`)
);

CREATE TABLE `unit_illustrator_m` (
    `unit_id` INTEGER NOT NULL,
    `illustrator_asset` TEXT NOT NULL,
    `illustrator_asset_en` TEXT,
    `release_tag` TEXT, `_encryption_release_id` INTEGER NULL,
    PRIMARY KEY (`unit_id`)
);

CREATE TABLE `unit_talk_voice_group_m` (
    `unit_id` INTEGER NOT NULL,
    `unit_talk_voice_group_id` INTEGER NOT NULL,
    PRIMARY KEY (`unit_id`,`unit_talk_voice_group_id`)
);

CREATE TABLE `unit_talk_voice_m` (
    `unit_talk_voice_id` INTEGER NOT NULL,
    `unit_talk_voice_group_id` INTEGER NOT NULL,
    `seq` INTEGER NOT NULL,
    `unit_type_id` INTEGER NOT NULL,
    `asset_voice_id` INTEGER NOT NULL,
    PRIMARY KEY (`unit_talk_voice_id`)
);

CREATE TABLE `multi_unit_asset_m` (
    `multi_unit_id` INTEGER NOT NULL,
    `still_asset` TEXT NOT NULL,
    `still_asset_en` TEXT,
    `release_tag` TEXT, `_encryption_release_id` INTEGER NULL,
    PRIMARY KEY (`multi_unit_id`)
);

CREATE TABLE `multi_unit_m` (
    `multi_unit_id` INTEGER NOT NULL,
    `unit_id` INTEGER NOT NULL,
    PRIMARY KEY (`multi_unit_id`,`unit_id`)
);

CREATE TABLE `multi_unit_switch_setting_m` (
    `multi_unit_switch_setting_id` INTEGER NOT NULL,
    `base_unit_id` INTEGER NOT NULL,
    `to_unit_id` INTEGER NOT NULL,
    `order_num` INTEGER NOT NULL,
    `scenario_char_asset_id` INTEGER NOT NULL,
    `character_name` TEXT,
    `character_name_en` TEXT,
    `asset_voice_id` INTEGER,
    `asset_background_id` INTEGER,
    PRIMARY KEY (`multi_unit_switch_setting_id`)
);

CREATE TABLE `album_series_m` (
    `album_series_id` INTEGER NOT NULL,
    `album_group_id` INTEGER NOT NULL,
    `album_tab_id` INTEGER NOT NULL,
    `order_num` INTEGER NOT NULL,
    `name` TEXT,
    `name_en` TEXT,
    `layout_type` INTEGER NOT NULL,
    `release_tag` TEXT, `_encryption_release_id` INTEGER NULL,
    PRIMARY KEY (`album_series_id`)
);

CREATE TABLE `album_series_thumbnail_asset_m` (
    `album_series_id` INTEGER NOT NULL,
    `start_date` TEXT NOT NULL,
    `thumbnail_asset` TEXT NOT NULL,
    `thumbnail_asset_en` TEXT,
    `release_tag` TEXT, `_encryption_release_id` INTEGER NULL,
    PRIMARY KEY (`album_series_id`,`start_date`)
);

CREATE TABLE `album_unit_series_m` (
    `album_unit_series_id` INTEGER NOT NULL,
    `album_series_id` INTEGER NOT NULL,
    `unit_id` INTEGER,
    `position` INTEGER NOT NULL,
    `release_date` TEXT,
    PRIMARY KEY (`album_unit_series_id`)
);

CREATE TABLE `unit_sign_asset_m` (
    `unit_id` INTEGER NOT NULL,
    `normal_card_id` INTEGER NOT NULL,
    `rank_max_card_id` INTEGER NOT NULL,
    `normal_icon_asset` TEXT NOT NULL,
    `normal_icon_asset_en` TEXT,
    `rank_max_icon_asset` TEXT NOT NULL,
    `rank_max_icon_asset_en` TEXT,
    `release_tag` TEXT, `_encryption_release_id` INTEGER NULL,
    PRIMARY KEY (`unit_id`)
);

CREATE TABLE `unit_level_limit_m` (
    `unit_level_limit_id` INTEGER NOT NULL,
    `unit_level_limit_group_id` INTEGER NOT NULL,
    `enhanced_max_level` INTEGER NOT NULL,
    `weight` INTEGER NOT NULL,
    PRIMARY KEY (`unit_level_limit_id`)
);

CREATE TABLE `unit_level_limit_pattern_m` (
    `unit_level_limit_id` INTEGER NOT NULL,
    `unit_level` INTEGER NOT NULL,
    `next_exp` INTEGER NOT NULL,
    `hp_diff` INTEGER NOT NULL,
    `smile_diff` INTEGER NOT NULL,
    `pure_diff` INTEGER NOT NULL,
    `cool_diff` INTEGER NOT NULL,
    `merge_exp` INTEGER NOT NULL,
    `merge_cost` INTEGER NOT NULL,
    `sale_price` INTEGER NOT NULL,
    PRIMARY KEY (`unit_level_limit_id`,`unit_level`)
);

CREATE TABLE `unit_rarity_m` (
    `rarity` INTEGER NOT NULL,
    `before_love_max` INTEGER NOT NULL,
    `after_love_max` INTEGER NOT NULL,
    `before_level_max` INTEGER NOT NULL,
    `after_level_max` INTEGER NOT NULL,
    `rank_up_cost` INTEGER NOT NULL,
    `exchange_point_rank_up_cost` INTEGER NOT NULL,
    `sort` INTEGER NOT NULL,
    `costume_level_limit` INTEGER NOT NULL,
    PRIMARY KEY (`rarity`)
);

CREATE TABLE `unit_removable_skill_exchange_m` (
    `unit_removable_skill_id` INTEGER NOT NULL,
    `next_unit_removable_skill_id` INTEGER NOT NULL,
    `amount` INTEGER NOT NULL,
    `game_coin_amount` INTEGER NOT NULL,
    PRIMARY KEY (`unit_removable_skill_id`)
);

CREATE TABLE `unit_removable_skill_live_effect_m` (
    `unit_removable_skill_id` INTEGER NOT NULL,
    `effect_type` INTEGER NOT NULL,
    `effect_interval` REAL,
    `trigger_type` INTEGER NOT NULL,
    `trigger_value` INTEGER NOT NULL,
    PRIMARY KEY (`unit_removable_skill_id`)
);

CREATE TABLE `accessory_base_setting_m` (
    `accessory_base_setting_id` INTEGER NOT NULL,
    `owning_capacity` INTEGER NOT NULL,
    `owning_material_capacity` INTEGER NOT NULL,
    PRIMARY KEY (`accessory_base_setting_id`)
);

CREATE TABLE `accessory_m` (
    `accessory_id` INTEGER NOT NULL,
    `name` TEXT NOT NULL,
    `name_en` TEXT,
    `rarity` INTEGER NOT NULL,
    `smile_max` INTEGER,
    `pure_max` INTEGER,
    `cool_max` INTEGER,
    `is_material` INTEGER NOT NULL,
    `effect_type` INTEGER,
    `default_max_level` INTEGER,
    `max_level` INTEGER,
    `accessory_asset_id` INTEGER NOT NULL,
    `trigger_type` INTEGER,
    `trigger_effect_type` INTEGER,
    `open_date` TEXT,
    PRIMARY KEY (`accessory_id`)
);

CREATE TABLE `accessory_asset_m` (
    `accessory_asset_id` INTEGER NOT NULL,
    `icon_asset` TEXT NOT NULL,
    `small_icon_asset` TEXT,
    `release_tag` TEXT, `_encryption_release_id` INTEGER NULL,
    PRIMARY KEY (`accessory_asset_id`)
);

CREATE TABLE `accessory_level_m` (
    `accessory_id` INTEGER NOT NULL,
    `level` INTEGER NOT NULL,
    `next_exp` INTEGER NOT NULL,
    `effect_range` INTEGER,
    `effect_value` REAL NOT NULL,
    `discharge_time` REAL NOT NULL,
    `trigger_value` INTEGER,
    `activation_rate` INTEGER NOT NULL,
    `unit_skill_combo_pattern_id` INTEGER,
    `spark_count_limit` INTEGER,
    `smile_diff` INTEGER,
    `pure_diff` INTEGER,
    `cool_diff` INTEGER,
    `grant_exp` INTEGER NOT NULL,
    `merge_cost` INTEGER NOT NULL,
    `sale_price` INTEGER NOT NULL,
    PRIMARY KEY (`accessory_id`,`level`)
);

CREATE TABLE `accessory_level_limit_over_m` (
    `base_rarity` INTEGER NOT NULL,
    `material_rarity` INTEGER NOT NULL,
    `amount` INTEGER NOT NULL,
    PRIMARY KEY (`base_rarity`,`material_rarity`)
);

CREATE TABLE `accessory_special_m` (
    `accessory_id` INTEGER NOT NULL,
    `unit_id` INTEGER NOT NULL,
    PRIMARY KEY (`accessory_id`)
);

CREATE TABLE `accessory_lottery_cost_m` (
    `accessory_lottery_cost_id` INTEGER NOT NULL,
    `status_type` INTEGER NOT NULL,
    `from_value` INTEGER NOT NULL,
    `to_value` INTEGER NOT NULL,
    `cost_value` INTEGER NOT NULL,
    PRIMARY KEY (`accessory_lottery_cost_id`)
);

CREATE TABLE `accessory_lottery_group_m` (
    `accessory_lottery_group_id` INTEGER NOT NULL,
    `from_cost` INTEGER NOT NULL,
    `to_cost` INTEGER NOT NULL,
    PRIMARY KEY (`accessory_lottery_group_id`)
);

CREATE TABLE `accessory_lottery_list_m` (
    `accessory_lottery_list_id` INTEGER NOT NULL,
    `accessory_lottery_group_id` INTEGER NOT NULL,
    `accessory_id` INTEGER NOT NULL,
    `weight` INTEGER NOT NULL,
    `start_date` TEXT,
    `end_date` TEXT,
    PRIMARY KEY (`accessory_lottery_list_id`)
);

CREATE TABLE `accessory_effect_target_m` (
    `accessory_id` INTEGER NOT NULL,
    `reference_type` INTEGER NOT NULL,
    `effect_target` INTEGER NOT NULL,
    PRIMARY KEY (`accessory_id`,`reference_type`,`effect_target`)
);

CREATE TABLE `unit_type_series_m` (
    `member_category` INTEGER NOT NULL,
    `unit_type_id` INTEGER NOT NULL,
    PRIMARY KEY (`member_category`,`unit_type_id`)
);

CREATE TABLE `sd_char_m` (
    `sd_char_id` INTEGER NOT NULL,
    `img_asset` TEXT NOT NULL,
    `member_category_id` INTEGER NOT NULL,
    `release_tag` TEXT, `_encryption_release_id` INTEGER NULL,
    PRIMARY KEY (`sd_char_id`)
);

CREATE TABLE `sub_unit_type_m` (
    `unit_type_id` INTEGER NOT NULL,
    `age` TEXT NOT NULL,
    `age_en` TEXT,
    `school` TEXT,
    `school_en` TEXT,
    `hobby` TEXT,
    `hobby_en` TEXT,
    `height` TEXT,
    `height_en` TEXT,
    `three_size` TEXT,
    `three_size_en` TEXT,
    PRIMARY KEY (`unit_type_id`)
);

CREATE TABLE `accessory_description_m` (
    `accessory_description_id` INTEGER NOT NULL,
    `description_asset` TEXT NOT NULL,
    `description_asset_en` TEXT,
    `release_tag` TEXT, `_encryption_release_id` INTEGER NULL,
    PRIMARY KEY (`accessory_description_id`)
);
