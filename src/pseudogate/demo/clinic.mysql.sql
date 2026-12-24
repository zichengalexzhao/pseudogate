-- MySQL and MariaDB copy of clinic.sql, the demo clinic for pseudogate's PHI mode, with the same
-- rows. Every person, employer, place and number here is made up: names are invented, emails and web
-- addresses use the reserved example.org domain, phone numbers use the fictional 555-01xx range,
-- IP addresses are in the private 10.0.0.0/8 block, and Social Security numbers use area 666 with
-- group 00, which is never issued and which no PHI mode stand-in uses. MySQL needs a length on
-- VARCHAR, writes a column's comment in its definition, and ignores a REFERENCES written beside a
-- column, so foreign keys are written at the end of each table. The rows below are clinic.sql's,
-- with photos cast to BINARY.

CREATE TABLE providers (
    id VARCHAR(255) PRIMARY KEY,
    full_name VARCHAR(255) NOT NULL,
    license_number VARCHAR(255) NOT NULL,
    specialty VARCHAR(255) NOT NULL COMMENT 'Clinical specialty the provider practices.',
    office_zip INTEGER
) DEFAULT CHARSET = utf8mb4;

CREATE TABLE patients (
    id VARCHAR(255) PRIMARY KEY,
    mrn VARCHAR(255) NOT NULL,
    first_name VARCHAR(255) NOT NULL,
    last_name VARCHAR(255) NOT NULL,
    full_name VARCHAR(255) NOT NULL,
    ssn VARCHAR(255),
    drivers_license VARCHAR(255),
    birth_date DATE NOT NULL,
    age INTEGER NOT NULL,
    sex VARCHAR(255),
    street_address VARCHAR(255),
    city VARCHAR(255),
    county VARCHAR(255),
    state VARCHAR(255),
    zip VARCHAR(255),
    email VARCHAR(255),
    phone VARCHAR(255),
    fax VARCHAR(255),
    photo BLOB,
    intake JSON,
    notes VARCHAR(255),
    primary_provider_id VARCHAR(255),
    deceased BOOLEAN NOT NULL,
    death_date DATE,
    employer VARCHAR(255),
    FOREIGN KEY (primary_provider_id) REFERENCES providers (id)
) DEFAULT CHARSET = utf8mb4;

CREATE TABLE visits (
    id VARCHAR(255) PRIMARY KEY,
    patient_id VARCHAR(255) NOT NULL,
    provider_id VARCHAR(255) NOT NULL,
    admit_date DATETIME NOT NULL,
    discharge_date DATE,
    length_of_stay_days INTEGER COMMENT 'Whole days between admit and discharge.',
    charge DECIMAL(10, 2) NOT NULL,
    reason_code VARCHAR(255) NOT NULL COMMENT 'Short code for the reason for the visit.',
    diagnosis_notes VARCHAR(255) COMMENT 'Free text a clinician wrote about the visit.',
    FOREIGN KEY (patient_id) REFERENCES patients (id),
    FOREIGN KEY (provider_id) REFERENCES providers (id)
) DEFAULT CHARSET = utf8mb4;

CREATE TABLE coverage (
    id VARCHAR(255) PRIMARY KEY,
    patient_id VARCHAR(255) NOT NULL,
    member_id VARCHAR(255) NOT NULL,
    policy_number VARCHAR(255) NOT NULL,
    account_number VARCHAR(255),
    plan_name VARCHAR(255),
    FOREIGN KEY (patient_id) REFERENCES patients (id)
) DEFAULT CHARSET = utf8mb4;

CREATE TABLE devices (
    id VARCHAR(255) PRIMARY KEY,
    patient_id VARCHAR(255) NOT NULL,
    udi VARCHAR(255) NOT NULL,
    serial_number VARCHAR(255) NOT NULL,
    implanted_on DATE,
    FOREIGN KEY (patient_id) REFERENCES patients (id)
) DEFAULT CHARSET = utf8mb4;

CREATE TABLE portal_logins (
    id VARCHAR(255) PRIMARY KEY,
    patient_id VARCHAR(255) NOT NULL,
    ip_address VARCHAR(255) NOT NULL,
    login_url VARCHAR(255) NOT NULL,
    logged_in_at DATETIME NOT NULL,
    FOREIGN KEY (patient_id) REFERENCES patients (id)
) DEFAULT CHARSET = utf8mb4;

CREATE TABLE transport (
    id VARCHAR(255) PRIMARY KEY,
    patient_id VARCHAR(255) NOT NULL,
    vin VARCHAR(255) NOT NULL,
    plate VARCHAR(255) NOT NULL,
    trip_date DATE NOT NULL,
    pickup_lat DOUBLE,
    pickup_lng DOUBLE,
    FOREIGN KEY (patient_id) REFERENCES patients (id)
) DEFAULT CHARSET = utf8mb4;

INSERT INTO providers VALUES
    ('PR-01', 'Ilsabet Marrowind', 'MD-ORX-71122', 'cardiology', 97405),
    ('PR-02', 'Cadwallon Fenwyck', 'MD-MAX-30418', 'family medicine', 2134),
    ('PR-03', 'Margolotte Xandrel', 'NP-WYX-11873', 'pulmonology', 82190);

-- Birth years 1931 and 1936 are 90 or more years back in 2026; 1937 is not.
-- Ages 93 and 90 are over 89; 89 is not. ZIP areas 821, 059 and 202 had 20,000 people or
-- fewer in the 2020 Census; 974, 100 and 021 had more.
INSERT INTO patients VALUES
    ('PT-0001', 'CLN-48213', 'Zephyrine', 'Quillfeather', 'Zephyrine Quillfeather', '666-00-4821', 'WY-DL-0042117',
     '1931-05-09', 93, 'F', '4410 Larkspur Hollow Rd', 'Quillmarsh', 'Thornwick County', 'OR', '97405',
     'zephyrine.q@example.org', '(503) 555-0142', '(503) 555-0143', CAST('photo-PT-0001' AS BINARY),
     '{"allergies": "penicillin", "emergency_contact": "Odalric Brisevaine"}', 'Lives with nephew Tybalt; prefers morning calls. Born 05/09/1931.',
     'PR-01', TRUE, '2025-11-03', 'Brindlemoor Lantern Works'),
    ('PT-0002', 'CLN-51907', 'Odalric', 'Brisevaine', 'Odalric Brisevaine', '666-00-7730', NULL,
     '1936-07-01', 90, 'M', '88 Kestrevar Lane', 'Brannockford', 'Ebbsworth County', 'WY', '82190',
     'odalric.b@example.org', '(307) 555-0118', NULL, NULL,
     '{"allergies": "none"}', 'Walks with a cane', 'PR-03', FALSE, NULL, NULL),
    ('PT-0003', 'CLN-60344', 'Yvaine', 'Ondrejka', 'Yvaine Ondrejka', '666-00-1189', 'VT-DL-5560213',
     '1937-02-11', 89, 'F', '12 Gwendraith Court', 'Velloway Springs', 'Isembard County', 'VT', '05901',
     'yvaine.o@example.org', '(802) 555-0167', NULL, CAST('photo-PT-0003' AS BINARY),
     NULL, NULL, 'PR-02', FALSE, NULL, NULL),
    ('PT-0004', 'CLN-72256', 'Hesperix', 'Pellinore', 'Hesperix Pellinore', '666-00-9022', NULL,
     '1981-03-14', 45, 'M', '301 Lysandre Avenue', 'Mabyn Heights', 'Quennell County', 'DC', '20202',
     'hesperix.p@example.org', '(202) 555-0131', '(202) 555-0132', NULL,
     '{"allergies": "latex"}', 'Works night shifts at Vexholt Cooperage', 'PR-01', FALSE, NULL, 'Vexholt Cooperage'),
    ('PT-0005', 'CLN-80415', 'Jorunn', 'Wystan', 'Jorunn Wystan', '666-00-3376', 'NY-DL-7781204',
     '1965-08-30', 61, 'F', '9 Rhosyn Place', 'Sefton Falls', 'Ulfric County', 'NY', '10001',
     'jorunn.w@example.org', '(212) 555-0175', NULL, NULL,
     NULL, 'Asked for large-print forms', 'PR-02', FALSE, NULL, 'Thistlewane Ferry Company'),
    ('PT-0006', 'CLN-83390', 'Corvina', 'Ozwin', 'Corvina Ozwin', '666-00-4410', NULL,
     '1996-12-02', 30, 'F', '77 Aldous Road', 'Quillmarsh', 'Thornwick County', 'OR', '97401-2210',
     'corvina.o@example.org', '(541) 555-0109', NULL, NULL,
     NULL, NULL, 'PR-01', FALSE, NULL, 'Vexholt Cooperage'),
    ('PT-0007', 'CLN-90128', 'Ximena', 'Ravelle', 'Ximena Ravelle', '666-00-2287', 'MA-DL-3304491',
     '1949-04-18', 77, 'F', '5 Florian Street', 'Zuleika Point', 'Bexley County', 'MA', '02134',
     'ximena.r@example.org', '(617) 555-0156', NULL, NULL,
     '{"allergies": "sulfa"}', NULL, 'PR-02', FALSE, NULL, 'Orrimund Glassworks'),
    ('PT-0008', 'CLN-93771', 'Lysandre', 'Perrault', 'Lysandre Perrault', NULL, NULL,
     '1974-10-25', 52, 'M', NULL, NULL, NULL, NULL, NULL,
     NULL, NULL, NULL, NULL,
     NULL, NULL, NULL, FALSE, NULL, NULL);

INSERT INTO visits VALUES
    ('VS-0001', 'PT-0001', 'PR-01', '2024-03-05 09:14:00', '2024-03-08', 3, 1840.00, 'I50.9', 'Fluid overload; diuretics adjusted'),
    ('VS-0002', 'PT-0001', 'PR-01', '2025-10-28 22:40:00', '2025-11-03', 6, 5120.50, 'I50.9', 'Readmitted; family at bedside'),
    ('VS-0003', 'PT-0002', 'PR-03', '2025-01-17 11:02:00', '2025-01-17', 0, 210.00, 'J44.9', NULL),
    ('VS-0004', 'PT-0003', 'PR-02', '2025-06-09 08:30:00', '2025-06-09', 0, 180.00, 'Z00.00', 'Annual exam'),
    ('VS-0005', 'PT-0004', 'PR-01', '2026-02-21 14:45:00', '2026-02-23', 2, 2675.25, 'R07.9', 'Chest pain ruled out'),
    ('VS-0006', 'PT-0005', 'PR-02', '2026-04-11 10:00:00', NULL, NULL, 95.00, 'Z00.00', NULL),
    ('VS-0007', 'PT-0007', 'PR-02', '2026-07-30 16:20:00', '2026-08-01', 2, 1460.00, 'J45.909', 'Asthma flare after move');

INSERT INTO coverage VALUES
    ('CV-01', 'PT-0001', 'MBR-77120-A', 'POL-OR-55012', 'ACCT-9921-Q', 'Silver Plus'),
    ('CV-02', 'PT-0002', 'MBR-30981-B', 'POL-WY-20877', NULL, 'Medicare Advantage'),
    ('CV-03', 'PT-0004', 'MBR-11604-C', 'POL-DC-90133', 'ACCT-4410-Z', 'Bronze'),
    ('CV-04', 'PT-0007', 'MBR-65532-D', 'POL-MA-34109', 'ACCT-7702-K', 'Gold');

-- 1934-02-11 is a non-birth date. In 2026 that year shows an age over 89.
INSERT INTO devices VALUES
    ('DV-01', 'PT-0001', '(01)00643169007222(21)DEMO-42', 'SN-DEMO-0042', '1934-02-11'),
    ('DV-02', 'PT-0004', '(01)00885074305588(21)DEMO-77', 'SN-DEMO-0077', '2024-01-30');

INSERT INTO portal_logins VALUES
    ('PL-01', 'PT-0001', '10.20.30.41', 'https://mychart.example.org/session/zq-4821', '2025-10-20 07:55:10'),
    ('PL-02', 'PT-0004', '10.20.30.42', 'https://mychart.example.org/session/hp-9022', '2026-02-24 19:03:44'),
    ('PL-03', 'PT-0004', '10.20.30.42', 'https://mychart.example.org/session/hp-9023', '2026-03-01 08:12:09'),
    ('PL-04', 'PT-0007', '10.20.30.47', 'https://mychart.example.org/session/xr-2287', '2026-08-02 12:30:00');

INSERT INTO transport VALUES
    ('TR-01', 'PT-0001', '1HGCM82633AO04352', 'DEMO-421', '2025-10-28', 44.0581, -123.0942),
    ('TR-02', 'PT-0002', '2FMDK3GCXBOB13577', 'DEMO-735', '2025-01-17', 41.1399, -104.8202);
