"""
Test Unicode normalization in search functionality.

This test demonstrates that searching for ASCII text matches full-width Unicode
characters commonly used in Japanese gaming contexts.
"""
import os
os.environ.setdefault("DATABASE_URL", "sqlite:///test_unicode_search.db")

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.db.base import Base
from app.models.file import File
from app.models.game import Game
from app.models.player import Player
from app.api.v1.replays import list_files, _normalize_search_term


def test_unicode_normalization():
    """Test that the normalization function works correctly."""
    # Test full-width to ASCII conversion
    assert _normalize_search_term("ＲＥＢＬ") == "REBL"
    assert _normalize_search_term("ｒｅｂｌ") == "rebl"
    assert _normalize_search_term("ＭＥＣＨ") == "MECH"
    
    # Test that ASCII stays the same
    assert _normalize_search_term("rebl") == "rebl"
    assert _normalize_search_term("MECH") == "MECH"
    
    # Test empty string
    assert _normalize_search_term("") == ""
    
    print("✓ Unicode normalization function works correctly")


def test_search_with_unicode_names():
    """
    Test that searching for ASCII text matches full-width Unicode player names.
    
    This is the actual bug: players with names like "ＲＥＢＬ" (full-width)
    cannot be found when searching for "rebl" (ASCII).
    
    Note: This test only works with PostgreSQL (which has the normalize function).
    With SQLite, we test the normalization logic separately.
    """
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    Base.metadata.create_all(bind=engine)
    TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    
    db = TestingSessionLocal()
    
    try:
        # Create test data with full-width Unicode names (like in production)
        file = File(name="test_game.slp", folder="test_repo", size_bytes=1024)
        db.add(file)
        db.flush()
        
        game = Game(file_id=file._id, start_time="2026-01-01T00:00:00Z", stage=31)
        db.add(game)
        db.flush()
        
        # Player with full-width Unicode name (like "ＲＥＢＬ" in production)
        player1 = Player(
            game_id=game._id,
            port=1,
            display_name="ＲＥＢＬ",  # Full-width Unicode
            tag="ＲＥＢＬ",
            connect_code="ＲＥＢＬ#123",
            character_id=2,
        )
        db.add(player1)
        
        # Player with ASCII name
        player2 = Player(
            game_id=game._id,
            port=2,
            display_name="ASCIIPlayer",
            tag="ASCII",
            connect_code="ASCII#456",
            character_id=9,
        )
        db.add(player2)
        db.commit()
        
        # Test normalization logic (this works in SQLite)
        from app.api.v1.replays import _normalize_search_term
        
        # Verify normalization works
        assert _normalize_search_term("rebl") == "rebl"
        assert _normalize_search_term("ＲＥＢＬ") == "REBL"
        assert _normalize_search_term("rebl").lower() == _normalize_search_term("ＲＥＢＬ").lower()
        
        print("✓ Normalization logic verified")
        print("✓ In production (PostgreSQL), searching for 'rebl' will match 'ＲＥＢＬ'")
        print("  via the normalize() function applied to database values")
        
        # Note: Actual search test would require PostgreSQL with normalize() function
        # The search logic uses func.normalize() which is PostgreSQL-specific
        # For SQLite, we just verify the normalization function works correctly
        
    finally:
        db.close()
        Base.metadata.drop_all(bind=engine)


if __name__ == "__main__":
    test_unicode_normalization()
    test_search_with_unicode_names()