CREATE SCHEMA pk_group_repro;

CREATE TABLE pk_group_repro.products (
    id INTEGER PRIMARY KEY,
    "First Stocked" DATE
);

CREATE TABLE pk_group_repro.stock_moves (
    product_id INTEGER NOT NULL REFERENCES pk_group_repro.products (id),
    quantity INTEGER NOT NULL
);

INSERT INTO pk_group_repro.products (id, "First Stocked") VALUES
    (1, DATE '2030-01-02'),
    (2, DATE '2030-01-02'),
    (3, NULL);

INSERT INTO pk_group_repro.stock_moves (product_id, quantity) VALUES
    (1, 2), (1, 3), (2, 7), (3, 11);
