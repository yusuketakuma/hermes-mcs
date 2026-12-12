-- Facility kind as a code from the fixed list, and the designated-facility answer for the two housing kinds.
-- The free-text kind stays as the detail carried only by kind_code 'other'.
ALTER TABLE facilities ADD COLUMN kind_code TEXT NOT NULL DEFAULT '' CHECK (kind_code IN
  ('', 'group_home', 'paid_home', 'serviced_housing', 'special_home', 'geriatric_facility',
   'medical_care_home', 'care_house', 'short_stay', 'disability_facility', 'other'));
ALTER TABLE facilities ADD COLUMN specified TEXT NOT NULL DEFAULT '' CHECK (specified IN ('', 'yes', 'no', 'unknown'));

-- Only a text exactly matching a choice's display becomes its code; anything else is 'other' keeping its text.
UPDATE facilities SET kind_code='group_home', kind='' WHERE kind='認知症対応型グループホーム';
UPDATE facilities SET kind_code='paid_home', kind='' WHERE kind='有料老人ホーム';
UPDATE facilities SET kind_code='serviced_housing', kind='' WHERE kind='サービス付き高齢者向け住宅';
UPDATE facilities SET kind_code='special_home', kind='' WHERE kind='特別養護老人ホーム';
UPDATE facilities SET kind_code='geriatric_facility', kind='' WHERE kind='介護老人保健施設';
UPDATE facilities SET kind_code='medical_care_home', kind='' WHERE kind='介護医療院';
UPDATE facilities SET kind_code='care_house', kind='' WHERE kind='養護・軽費老人ホーム';
UPDATE facilities SET kind_code='short_stay', kind='' WHERE kind='短期入所';
UPDATE facilities SET kind_code='disability_facility', kind='' WHERE kind='障害者の施設';
UPDATE facilities SET kind_code='other' WHERE kind<>'' AND kind_code='';
