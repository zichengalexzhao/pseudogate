-- A made-up pottery club in BIRD Mini-Dev's SQLite layout: column names with spaces, dates
-- kept as text, a column holding integers and text, one holding integers and reals, an
-- integer past 2**40 after thousands of small ones, a column of nothing but NULL and a blob.
-- Every person, email and phone number here is invented.

CREATE TABLE member (
    member_id TEXT PRIMARY KEY,
    first_name TEXT,
    last_name TEXT,
    email TEXT,
    phone TEXT,
    "Join Date" DATE,
    "Dues Paid" REAL,
    studio_key INTEGER,
    locker INTEGER,
    position TEXT,
    bio TEXT
);

INSERT INTO member VALUES
    ('mem01', 'Odalys', 'Brennick', 'odalys.brennick@example.com', '(201) 555-0142', '2022-09-14', 45.5, 3, NULL, 'Glaze lead', 'Teaches the Tuesday wheel class; email odalys.brennick@example.com about glaze tests.'),
    ('mem02', 'Tamsin', 'Okoro', 'tamsin.okoro@example.org', '(201) 555-0187', '2023-01-08', 60.0, 4, NULL, 'Member', 'Hand-builder who sells mugs at the holiday sale with Juno Ashgrove.'),
    ('mem03', 'Wren', 'Halvorsen', 'wren.h@example.net', '(347) 555-0119', '2023-03-22', 45.5, 7, NULL, 'Kiln steward', 'Loads the kiln on Fridays. Call Wren on (347) 555-0119 if a firing runs late.'),
    ('mem04', 'Idris', 'Castellane', 'idris.castellane@example.com', '(347) 555-0163', '2023-06-30', 30.25, 12, NULL, 'Member', 'New to clay; shares a shelf with Bram Udeh.'),
    ('mem05', 'Marisol', 'Feaney', 'marisol.feaney@example.org', '(718) 555-0101', '2024-02-11', 60.0, 15, NULL, 'Treasurer', 'Keeps the club accounts and orders glaze in bulk every spring.'),
    ('mem06', 'Bram', 'Udeh', 'bram.udeh@example.net', '(718) 555-0175', '2024-05-19', 0.0, 21, NULL, 'Member', 'Joined for the raku nights and stayed for the slab work.'),
    ('mem07', 'Juno', 'Ashgrove', 'juno.ashgrove@example.com', '(917) 555-0128', '2024-08-02', 45.5, 1099511627776, NULL, 'Member', 'Restores old wheels; ask Juno before moving the blue one.'),
    ('mem08', 'Petra', 'Lindqvist', 'petra.lindqvist@example.org', '(917) 555-0196', '2025-01-15', 30.25, 1099511627790, NULL, 'Secretary', 'Writes the newsletter; send items to petra.lindqvist@example.org.');

CREATE TABLE event (
    event_id INTEGER PRIMARY KEY,
    event_name TEXT,
    "Event Date" DATETIME,
    host TEXT REFERENCES member (member_id),
    seats INTEGER,
    cone NUMERIC,
    flyer BLOB,
    notes TEXT
);

INSERT INTO event VALUES
    (1, 'Wheel basics', '2023-02-04 10:00:00', 'mem01', 12, 6, X'89504E47', 'Bring your own apron. Odalys Brennick will have spare towels.'),
    (2, 'Raku night', '2023-05-17 18:30:00', 'mem03', 8, 5.5, NULL, 'Outdoor firing; Wren Halvorsen asks everyone to wear closed shoes.'),
    (3, 'Open studio', '2023-09-09 13:00:00', 'mem03', 'open', 6, NULL, 'No booking needed.'),
    (4, 'Glaze chemistry', '2024-03-12 19:00:00', 'mem01', 10, 10, X'FFD8FFE0', 'Bring a notebook and your own apron; Odalys will share test tiles.'),
    (5, 'Holiday sale', '2024-12-07 09:00:00', 'mem05', 'open', 6.5, NULL, 'Marisol Feaney takes payments at the door.'),
    (6, 'Slab building', '2025-02-22 11:00:00', 'mem08', 14, 6, NULL, 'Clay provided. Questions to petra.lindqvist@example.org.');

-- 3,000 kiln readings whose last counter is past 2**40, after 2,999 small ones.
CREATE TABLE kiln_log (
    reading_id INTEGER PRIMARY KEY,
    firing_id INTEGER,
    temperature REAL,
    counter INTEGER
);

INSERT INTO kiln_log
WITH RECURSIVE reading (i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM reading WHERE i < 3000)
SELECT i, 1 + i / 500, 20.0 + (i % 500) * 2.5, CASE WHEN i = 3000 THEN 1099511627776 ELSE i END FROM reading;
