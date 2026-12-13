CREATE TABLE `kg_item_m` (
    `item_id` INTEGER NOT NULL,
    `item_tab_id` INTEGER NOT NULL,
    `name` TEXT,
    `name_en` TEXT,
    `item_category_id` INTEGER,
    `item_sub_category_id` INTEGER,
    `effect_value` INTEGER,
    `image_asset` TEXT,
    `image_asset_en` TEXT,
    `icon_image_asset` TEXT,
    `icon_image_asset_en` TEXT,
    `description` TEXT,
    `description_en` TEXT,
    `rank` INTEGER,
    `enhancement_exp_id` INTEGER,
    `enhancement_pattern_id` INTEGER,
    `merchandise_group_id` INTEGER,
    `merchandise_flag` INTEGER NOT NULL,
    `release_tag` TEXT, `_encryption_release_id` INTEGER NULL,
    PRIMARY KEY (`item_id`)
);

CREATE INDEX `idx_category_id` ON `kg_item_m`(`item_category_id`);

CREATE TABLE `award_m` (
    `award_id` INTEGER NOT NULL,
    `name` TEXT NOT NULL,
    `name_en` TEXT,
    `description` TEXT NOT NULL,
    `description_en` TEXT,
    `img_asset` TEXT NOT NULL,
    `img_asset_en` TEXT,
    `sort` INTEGER NOT NULL,
    `di_asset_display_flag` INTEGER NOT NULL,
    `release_tag` TEXT, `_encryption_release_id` INTEGER NULL,
    PRIMARY KEY (`award_id`)
);

CREATE TABLE `background_m` (
    `background_id` INTEGER NOT NULL,
    `name` TEXT NOT NULL,
    `name_en` TEXT,
    `description` TEXT NOT NULL,
    `description_en` TEXT,
    `img_asset` TEXT NOT NULL,
    `thumbnail_asset` TEXT NOT NULL,
    `sort` INTEGER NOT NULL,
    `background_shader_param_id` INTEGER,
    `background_flash_param_id` INTEGER,
    `release_tag` TEXT, `_encryption_release_id` INTEGER NULL,
    PRIMARY KEY (`background_id`)
);

CREATE TABLE `background_shader_param_m` (
    `background_shader_param_id` INTEGER NOT NULL,
    `type_id` INTEGER NOT NULL,
    `params` TEXT NOT NULL,
    `release_tag` TEXT, `_encryption_release_id` INTEGER NULL,
    PRIMARY KEY (`background_shader_param_id`)
);

CREATE TABLE `background_flash_m` (
    `background_flash_param_id` INTEGER NOT NULL,
    `flash_asset` TEXT NOT NULL,
    `movie_name` TEXT NOT NULL,
    `start_frame` TEXT NOT NULL,
    `release_tag` TEXT, `_encryption_release_id` INTEGER NULL,
    PRIMARY KEY (`background_flash_param_id`)
);

CREATE TABLE `live_se_m` (
    `live_se_id` INTEGER NOT NULL,
    `name` TEXT NOT NULL,
    `name_en` TEXT,
    `description` TEXT NOT NULL,
    `description_en` TEXT,
    `sort` INTEGER NOT NULL,
    PRIMARY KEY (`live_se_id`)
);

CREATE TABLE `live_se_group_m` (
    `live_se_id` INTEGER NOT NULL,
    `live_se_asset_type` INTEGER NOT NULL,
    `se_asset` TEXT NOT NULL,
    `release_tag` TEXT, `_encryption_release_id` INTEGER NULL,
    PRIMARY KEY (`live_se_id`,`live_se_asset_type`)
);

CREATE TABLE `live_notes_icon_m` (
    `live_notes_icon_id` INTEGER NOT NULL,
    `name` TEXT NOT NULL,
    `name_en` TEXT,
    `sort` INTEGER NOT NULL,
    `release_tag` TEXT, `_encryption_release_id` INTEGER NULL,
    PRIMARY KEY (`live_notes_icon_id`)
);

CREATE TABLE `live_notes_icon_asset_m` (
    `live_notes_icon_id` INTEGER NOT NULL,
    `tap_type` INTEGER NOT NULL,
    `attribute_id` INTEGER NOT NULL,
    `icon_asset` TEXT NOT NULL,
    `release_tag` TEXT, `_encryption_release_id` INTEGER NULL,
    PRIMARY KEY (`live_notes_icon_id`,`tap_type`,`attribute_id`)
);

CREATE TABLE `recovery_item_m` (
    `recovery_item_id` INTEGER NOT NULL,
    `name` TEXT NOT NULL,
    `name_en` TEXT,
    `recovery_type` INTEGER NOT NULL,
    `recovery_value` INTEGER NOT NULL,
    `small_asset` TEXT,
    `small_asset_en` TEXT,
    `middle_asset` TEXT,
    `middle_asset_en` TEXT,
    `large_asset` TEXT,
    `large_asset_en` TEXT,
    `description` TEXT NOT NULL,
    `description_en` TEXT,
    `release_tag` TEXT, `_encryption_release_id` INTEGER NULL,
    PRIMARY KEY (`recovery_item_id`)
);

CREATE TABLE `change_delegate_item_m` (
    `item_id` INTEGER NOT NULL,
    `unit_type_id` INTEGER NOT NULL,
    `rarity` INTEGER NOT NULL,
    PRIMARY KEY (`item_id`)
);

CREATE TABLE `change_delegate_item_amount_m` (
    `unit_rarity` INTEGER NOT NULL,
    `item_rarity` INTEGER NOT NULL,
    `amount` INTEGER NOT NULL,
    `cost_game_coin_amount` INTEGER NOT NULL,
    PRIMARY KEY (`unit_rarity`,`item_rarity`)
);

CREATE TABLE `buff_item_m` (
    `item_id` INTEGER NOT NULL,
    `buff_type` INTEGER NOT NULL,
    `buff_logic` INTEGER NOT NULL,
    `buff_amount` INTEGER NOT NULL,
    `limit_logic` INTEGER NOT NULL,
    `limit_amount` INTEGER NOT NULL,
    `event_id` INTEGER,
    PRIMARY KEY (`item_id`)
);

CREATE TABLE `unit_enhance_item_m` (
    `item_id` INTEGER NOT NULL,
    `unit_id` INTEGER,
    `rarity` INTEGER,
    `enhance_type` INTEGER NOT NULL,
    `enhance_amount` INTEGER NOT NULL,
    PRIMARY KEY (`item_id`)
);

CREATE TABLE `lottery_ticket_item_m` (
    `item_id` INTEGER NOT NULL,
    `lottery_ticket_id` INTEGER NOT NULL,
    PRIMARY KEY (`item_id`)
);

CREATE TABLE `unit_reinforce_item_m` (
    `item_id` INTEGER NOT NULL,
    `reinforce_type` INTEGER NOT NULL,
    `addition_value` INTEGER NOT NULL,
    `event_id` INTEGER,
    PRIMARY KEY (`item_id`)
);

CREATE TABLE `unit_reinforce_item_target_unit_m` (
    `item_id` INTEGER NOT NULL,
    `unit_id` INTEGER NOT NULL,
    PRIMARY KEY (`item_id`,`unit_id`)
);

CREATE TABLE `item_exchange_m` (
    `item_id` INTEGER NOT NULL,
    `next_item_id` INTEGER NOT NULL,
    `amount` INTEGER NOT NULL,
    `game_coin_amount` INTEGER NOT NULL,
    PRIMARY KEY (`item_id`)
);

CREATE TABLE `user_rank_up_item_m` (
    `item_id` INTEGER NOT NULL,
    `use_limit_rank` INTEGER,
    `use_limit_rank_min` INTEGER,
    PRIMARY KEY (`item_id`)
);

CREATE TABLE `buff_item_use_limit_time_m` (
    `buff_item_use_limit_time_id` INTEGER NOT NULL,
    `start_time` TEXT NOT NULL,
    `end_time` TEXT NOT NULL,
    PRIMARY KEY (`buff_item_use_limit_time_id`)
);

CREATE TABLE `item_expire_m` (
    `add_type` INTEGER NOT NULL,
    `item_id` INTEGER NOT NULL,
    `expire_date` TEXT NOT NULL,
    PRIMARY KEY (`add_type`,`item_id`)
);

CREATE TABLE `memories_m` (
    `memories_id` INTEGER NOT NULL,
    `img_asset` TEXT NOT NULL,
    `background_shader_param_id` INTEGER,
    `background_flash_param_id` INTEGER,
    `release_tag` TEXT, `_encryption_release_id` INTEGER NULL,
    PRIMARY KEY (`memories_id`)
);
